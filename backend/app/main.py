"""FastAPI surface for the SRE copilot."""
from __future__ import annotations

import json
import os
import re

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, HTTPException, Response  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import StreamingResponse  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from . import aws_signals, graph, report_html, sdk_agent, sessions, topology  # noqa: E402

app = FastAPI(title="SRE Copilot", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[os.getenv("FRONTEND_ORIGIN", "http://localhost:3000")],
    allow_methods=["*"], allow_headers=["*"],
)


class Ask(BaseModel):
    question: str


class Chat(BaseModel):
    question: str
    session_id: str | None = None


@app.get("/topology")
def get_topology():
    """The stored graph the UI renders (stable — refreshed by the sync job, not per request)."""
    return topology.load()


@app.get("/topology/l7")
def topology_l7():
    """Stored Layer-7 (application) topology built by sync/build_l7 — services + datastore/
    external edges + endpoint golden signals. Empty shape if it hasn't been built yet."""
    import json
    p = os.path.join(os.path.dirname(__file__), "data", "l7.json")
    if not os.path.exists(p):
        return {"nodes": [], "datastore_edges": [], "external_edges": [], "endpoints": [], "window": None}
    with open(p) as fh:
        return json.load(fh)


@app.get("/topology/aws")
def topology_aws():
    """AWS-native inventory discovered by sync/discover_aws — full fleet + network fabric +
    load-balancer ingress. Empty shape if discovery hasn't run yet."""
    import json
    p = os.path.join(os.path.dirname(__file__), "data", "aws_inventory.json")
    if not os.path.exists(p):
        return {"instances": [], "load_balancers": [], "vpcs": [], "subnets": []}
    with open(p) as fh:
        return json.load(fh)


@app.get("/health/{service_id}")
def service_health(service_id: str):
    """Raw live health for one service (bypasses the agent — handy for debugging / the graph overlay)."""
    if not topology.service(service_id):
        raise HTTPException(404, f"unknown service {service_id}")
    sel = topology.selectors(service_id)
    return {
        "service_id": service_id,
        "alarms": aws_signals.alarms_matching(sel["ips"]),
        "target_health": aws_signals.target_health(sel["target_groups"]),
        "instances": aws_signals.instance_status_by_ip(sel["ips"]),
    }


@app.get("/firing")
def firing():
    return {"firing": aws_signals.firing_alarms()}


@app.get("/graph")
def full_graph(live: bool = True):
    """The full-fleet map imported from Graphify. With live=true (default), every real
    node is annotated with current health from firing alarms + instance state."""
    return graph.health_overlay() if live else graph.load()


@app.get("/architecture")
def architecture():
    """Nested containment view (VPC -> platform -> AZ -> EC2 service) for Cytoscape,
    with live health on each leaf."""
    return graph.architecture()


@app.get("/packing")
def packing():
    """Hierarchical data (root -> platform -> service) + real flows for the
    circle-packing view, with live health and size metrics per service."""
    return graph.packing()


@app.get("/reveal-data")
def reveal_data(response: Response):
    """Live data in the Reveal Map's schema ({platforms, flows}) — consumed by the
    friend's Reveal Map bundle via window.__resources.topoData."""
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return graph.reveal_data()


@app.post("/ask")
async def ask(body: Ask):
    """Single-shot NL question -> structured diagnosis (runs on the Agent SDK / Opus, legacy)."""
    if not body.question.strip():
        raise HTTPException(400, "empty question")
    reply, _ = await sdk_agent.run(body.question, None)
    if reply["kind"] == "diagnosis":
        return reply["diagnosis"]
    return {"severity": "watch", "summary": reply["text"], "path": [], "checked": [], "recommended": []}


@app.post("/chat")
async def chat(body: Chat):
    """Multi-turn chat with memory (Agent SDK session resume, Opus via subscription).
    Send `session_id` to continue a conversation (omit it to start one); the reply is
    either a text turn or a structured diagnosis. Returns the session_id to reuse next turn."""
    q = body.question.strip()
    if not q:
        raise HTTPException(400, "empty question")
    sid = body.session_id or sessions.new_id()
    sessions.ensure_session(sid, title=q)          # first turn sets the title
    sessions.record_message(sid, "user", "text", q)
    reply, sdk_sid = await sdk_agent.run(q, sessions.sdk_session(sid))
    if sdk_sid:
        sessions.set_sdk_session(sid, sdk_sid)
    if reply.get("kind") == "diagnosis":
        sessions.record_message(sid, "assistant", "diagnosis", reply["diagnosis"])
    elif reply.get("kind") == "report":
        sessions.record_message(sid, "assistant", "report", reply["report"])
    else:
        sessions.record_message(sid, "assistant", "text", reply.get("text", ""))
    return {"session_id": sid, "reply": reply}


def _persist_reply(sid: str, reply: dict, sdk_sid: str | None) -> None:
    """Store one finished assistant turn (same rules as /chat)."""
    if sdk_sid:
        sessions.set_sdk_session(sid, sdk_sid)
    if reply.get("kind") == "diagnosis":
        sessions.record_message(sid, "assistant", "diagnosis", reply["diagnosis"])
    elif reply.get("kind") == "report":
        sessions.record_message(sid, "assistant", "report", reply["report"])
    else:
        sessions.record_message(sid, "assistant", "text", reply.get("text", ""))


@app.post("/chat/stream")
async def chat_stream(body: Chat):
    """Same as /chat, but streams live investigation progress as SSE while the agent
    runs — `thinking` / `tool` / `agent` events, then one `final` event carrying the
    normal {session_id, reply} payload. The reply is persisted by the agent task
    itself, so a client that disconnects mid-run still gets the answer in history."""
    q = body.question.strip()
    if not q:
        raise HTTPException(400, "empty question")
    sid = body.session_id or sessions.new_id()
    sessions.ensure_session(sid, title=q)
    sessions.record_message(sid, "user", "text", q)
    resume = sessions.sdk_session(sid)

    async def gen():
        async for ev in sdk_agent.run_streaming(
                q, resume, on_done=lambda reply, sdk_sid: _persist_reply(sid, reply, sdk_sid)):
            if ev["type"] == "final":
                ev = {"type": "final", "session_id": sid, "reply": ev["reply"]}
            yield f"data: {json.dumps(ev, default=str)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@app.post("/report")
async def report(body: Chat):
    """/report command: run the report-writer agent directly (deterministic path).

    Reuses the Chat body; `session_id` (optional) threads recent conversation context
    into the report scope and records the result in that session's history."""
    q = body.question.strip()
    if not q:
        raise HTTPException(400, "empty report request")
    sid = body.session_id or sessions.new_id()
    sessions.ensure_session(sid, title=f"/report {q}")
    sessions.record_message(sid, "user", "text", f"/report {q}")
    context = ""
    if body.session_id:
        recent = sessions.get_transcript(sid)[-10:]
        lines = []
        for m in recent:
            if m.get("text"):
                lines.append(f'{m["role"]}: {m["text"][:400]}')
            elif m.get("kind") == "diagnosis":
                lines.append(f'assistant (diagnosis): {json.dumps(m["diagnosis"])[:400]}')
        context = "\n".join(lines)
    reply, _ = await sdk_agent.run_report(q, context)
    if reply.get("kind") == "report":
        sessions.record_message(sid, "assistant", "report", reply["report"])
    else:
        sessions.record_message(sid, "assistant", "text", reply.get("text", ""))
    return {"session_id": sid, "reply": reply}


@app.get("/reports/{report_id}")
def get_report(report_id: str, download: int = 0):
    """Serve a generated report. Hex-uuid ids only — anything else 404s (no traversal)."""
    if not re.fullmatch(r"[0-9a-f]{32}", report_id):
        raise HTTPException(404, "no such report")
    path = report_html.reports_dir() / f"{report_id}.html"
    if not path.is_file():
        raise HTTPException(404, "no such report")
    headers = {}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="sre-report-{report_id[:8]}.html"'
    return Response(path.read_text(encoding="utf-8"), media_type="text/html", headers=headers)


@app.post("/chat/reset")
def chat_reset(body: Chat):
    """Delete a conversation from durable storage (removes it from history too)."""
    if body.session_id:
        sessions.reset(body.session_id)
    return {"ok": True}


@app.get("/chat/list")
def chat_list():
    """Past conversations (most-recent first) — for a history sidebar. Durable across restarts."""
    return {"sessions": sessions.list_sessions()}


@app.get("/chat/history/{session_id}")
def chat_history(session_id: str):
    """Full transcript of one past conversation, in the frontend's message shape, to re-open it."""
    return {"session_id": session_id, "messages": sessions.get_transcript(session_id)}


@app.get("/")
def root():
    return {"ok": True, "services": topology.service_ids()}
