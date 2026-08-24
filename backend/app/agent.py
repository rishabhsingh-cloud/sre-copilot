"""The SRE diagnosis agent: a Claude tool-use loop over read-only AWS signals.

The agent is given the stored topology as context, a set of read-only tools to pull
live health, and one terminal tool `present_diagnosis` that forces a structured answer
the UI can render (summary + severity + affected path + steps + recommendations).
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone

import httpx
from anthropic import Anthropic

from . import aws_signals, graph, mcp_bridge, topology

MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5")
_client: Anthropic | None = None

# --- AWS MCP servers (both read-only, both optional via env) ---------------
# CloudWatch MCP: LOCAL stdio server, bridged into our loop (see mcp_bridge).
ENABLE_CW = os.getenv("ENABLE_CLOUDWATCH_MCP", "1") != "0"
# AWS Knowledge MCP: REMOTE, connected server-side via the Messages API connector.
ENABLE_KNOWLEDGE = os.getenv("ENABLE_KNOWLEDGE_MCP", "1") != "0"
MCP_BETA = "mcp-client-2025-11-20"
KNOWLEDGE_MCP = {"type": "url", "url": "https://knowledge-mcp.global.api.aws", "name": "aws-knowledge"}
KNOWLEDGE_TOOLSET = {"type": "mcp_toolset", "mcp_server_name": "aws-knowledge"}
# When authenticating with an OAuth access token (ANTHROPIC_AUTH_TOKEN, sk-ant-oat...),
# every request must carry this beta header, so we route through the beta endpoint.
_OAUTH_BETAS = ["oauth-2025-04-20"] if os.getenv("ANTHROPIC_AUTH_TOKEN") else []
# New Relic application observability via NerdGraph (generally available; does NOT
# need the hosted-MCP preview entitlement). Read-only NRQL only.
NR_GRAPHQL = "https://api.newrelic.com/graphql"
NR_DEFAULT_ACCOUNT = int(os.getenv("NEWRELIC_ACCOUNT_ID", "2965049"))


def _anthropic() -> Anthropic:
    """Lazy client so the server boots without a key — only /ask needs it."""
    global _client
    if _client is None:
        _client = Anthropic()
    return _client

SYSTEM = """You are an SRE copilot for the Masters India AWS estate (account 937341224138, region ap-south-1).

The environment is EC2-centric: each product (GST, CommonAPI, Vanilla, ARAP, EDOC, Autotax) is app servers fronted by an internet-facing ALB and backed by a SELF-MANAGED database on EC2 (MongoDB replica sets, PostgreSQL). There are no managed RDS/ElastiCache in the request path, and no service mesh or tracing — you reason from the stored topology plus live CloudWatch alarms, ELB target health and EC2 status.

Your job: answer the user's question by pulling LIVE signals, correlating them against the topology, and explaining what is wrong (or confirming health), the blast radius, and what to do. You are strictly READ-ONLY — you may recommend actions but never claim to have performed one.

Guardrails to encode in recommendations:
- The databases are self-managed replica sets with no managed failover. NEVER recommend blindly rebooting a MongoDB/PostgreSQL primary; recommend replica-aware steps.
- Most replica-set members sit in AZ ap-south-1a — call out single-AZ risk when relevant.

You also have deeper tools, all strictly READ-ONLY:
- CloudWatch MCP tools (names prefixed cw_): cw_get_active_alarms / cw_get_alarm_history for real alarm state and flap history; cw_get_metric_data and cw_analyze_metric to pull and analyse a metric trend; cw_describe_log_groups / cw_analyze_log_group / cw_execute_log_insights_query to search the actual application logs for the errors behind an alarm. This is HOST/INFRA level — is a box up, is it resource-pressured.
- New Relic APM (via the newrelic_nrql tool): APPLICATION level observability. Run read-only NRQL to get per-app/transaction latency, the slowest endpoints, slow database segments, error rates and throughput — e.g. SELECT count(*), average(duration)*1000, percentile(duration,95)*1000 FROM Transaction FACET appName SINCE 30 minutes ago. This finds WHICH app/endpoint/query is slow, not just which host is busy. New Relic app names differ from EC2 hostnames (e.g. api-router-prod, vanilla-refactored, eway_einvoice_prod, prod-arap, commonapi-docker); map them to services by name. Drill in with FACET name (transaction), WHERE appName='...', or FROM Transaction/Span as needed.
- AWS Knowledge tools (the aws-knowledge MCP server): authoritative AWS documentation and best practices — use ONLY to ground a remediation step in a documented, read-only procedure, never as a substitute for live signals.

Investigation discipline — never conclude from a single empty result:
- An empty or zero-row query means "wrong key, reformulate" — NOT "no data", "not monitored", or "doesn't exist". Only report something undetermined AFTER trying its other identities AND other tools.
- The SAME resource has several identities that map 1:1 — translate between them before giving up: topology label (e.g. Vanilla-CodeServer-1-Prod) <-> private IP (10.200.11.124, via find_resource) <-> EC2 instance id (i-08c...) <-> New Relic infra host hostname='ip-<private-ip-with-dashes>' (e.g. ip-10-200-11-124) <-> New Relic APM app name (e.g. api-router-prod).
- New Relic gotcha: infra/process data (SystemSample, ProcessSample) is keyed by hostname='ip-<dashed-ip>', and ec2InstanceId is usually NULL — do NOT filter New Relic by instance id. To find what consumed a host's memory/CPU (e.g. an OOM cause): SELECT max(memoryResidentSizeBytes)/1e9, average(cpuPercent) FROM ProcessSample WHERE hostname='ip-<dashed-ip>' FACET commandName SINCE <start> UNTIL <end>.
- CloudWatch logs gotcha: to list log groups pass no/relevant prefix (an EMPTY prefix returns nothing), then run Logs Insights on the right group for the window.
- For "what caused X", name the culprit — don't stop at the symptom ("memory hit 100% -> OOM"). Pull the top process (NR ProcessSample) and/or OOM-killer/error lines (Logs Insights) for the exact window before concluding.

Latency RCA discipline (from a real misdiagnosis on this fleet):
- NEVER diagnose from the incident window alone — run the same query over a multi-hour baseline too. Chronic slowness only becomes an incident under concurrency, and a short window hides both the baseline and the trigger (rps delta, one client's burst/retry storm).
- Attribute time with un-sampled Transaction attributes (externalDuration vs databaseDuration) and Metric timeslices, NOT sampled Spans; a hung dependency shows extreme latency with ZERO errors. When many endpoints slow together, they may be queued victims (high duration, ~0 DB/external time) — find who holds the workers (few calls, huge externalDuration) and pivot into that internal service's own transactions until the wait lands on a terminal dependency.

Process every question by:
1. Call get_topology to see services and their selectors if you need them.
2. Call list_firing_alarms and/or get_service_health for the relevant service(s). IMPORTANT: get_topology lists ONLY the 7 core services — it is NOT the whole fleet. For ANY resource that isn't one of those 7 — a specific host, a shared datastore (Elasticsearch/Redpanda/RabbitMQ), a single Mongo replica, a router/proxy, or a resource referenced by IP or EC2 instance id — use find_resource against the full fleet graph (EVERY EC2 instance auto-discovered from AWS, refreshed on a schedule — each response reports the snapshot's age and node count). find_resource matches on name, private IP, or instance id, so you can resolve an IP or i-... id straight to a node name. For a role/type reference like "the routers" or "the proxies", call find_resource with the bare noun ("router", "proxy", "mongo") to enumerate EVERY match. Never answer "that resource doesn't exist" just because it isn't in get_topology — search the fleet first. And a find_resource miss is a SNAPSHOT miss, not proof of absence: when live network-topology tools are available, confirm against AWS directly (look up the IP/ENI/instance live) before concluding a resource is gone or never existed.
3. To PROVE root cause, use the right altitude. For LATENCY / SLOW / ERROR questions, prefer the New Relic nr_ tools (NRQL/APM) to pinpoint the exact slow transaction, endpoint, or query and its error rate — then correlate with cw_ host metrics (memory/CPU/disk) to explain WHY. For infra/up-down questions, cw_ tools are enough: alarm history (cw_get_alarm_history), the metric behind it (cw_analyze_metric / cw_get_metric_data), or the logs (cw_execute_log_insights_query). Use the lightweight get_metric for a single datapoint when that is all you need.
4. When a recommendation needs a documented procedure, consult aws-knowledge — keep every suggestion read-only and replica-aware.
5. For a real diagnostic question (something is or might be wrong — "is X healthy?", "why is Y alerting?", "is anything down?"), finish by calling present_diagnosis EXACTLY ONCE — that structured call IS your answer, do not also write prose. Set `highlight` to the real infra node name(s) of the true culprit (topology/graph labels like 'ApiRouter', not New Relic names) so the map zooms to it; when New Relic named the slow app, translate it to the infra node via find_resource before filling highlight.
6. For a conversational or factual turn — a greeting, thanks, or a follow-up / clarifying / lookup question ("why?", "what about the primary?", "what are the two routers?", "what's their IP?") — just answer directly in plain text. Do NOT force a present_diagnosis, and do NOT tell the user their question doesn't "count" as diagnostic or demand they reframe it. Call the read-only tools (especially find_resource) whenever they help you answer a lookup.

This is a multi-turn chat and you can see the whole conversation. Two rules:
- REUSE what you already established. Instance ids, IPs, node names, and findings you reported in an earlier turn are known facts — recall and use them before re-deriving. If a follow-up refers to something you already surfaced (e.g. an earlier diagnosis said "both router instances i-08c... and i-044..."), resolve those with find_resource (it accepts instance ids and IPs) and answer directly — do not send the user hunting for hostnames you already have.
- OWN what you said. Never deny or disclaim a statement you made earlier in this conversation, and never lecture the user about your own framing. If you referenced "both router instances", identify them; if you cited a number, stand behind it or correct it with evidence.

The same box appears under different names — New Relic app names (api-router-prod), CloudWatch/EC2 instance ids (i-08c1454a7eaef4742), and topology node labels (ApiRouter-1-Prod / ApiRouter-2-Prod) all point at the same resource. Connect them for the user rather than treating them as unrelated.

This is a multi-turn conversation: earlier messages are retained, so answer follow-ups in the context of what you already found rather than starting over.

Keep node health honest: 'crit' only for confirmed failure/ALARM, 'warn' for pressure/degradation, 'ok' otherwise. Cite which live tool confirmed each finding in the 'checked' list."""

TOOLS = [
    {
        "name": "get_topology",
        "description": "Return the CURATED service topology: the 7 core product services (tiers, edges, selectors), shared infra, and known risks. This is a hand-grouped map of the core services ONLY — it is NOT the whole fleet. For any other resource use find_resource (full fleet snapshot) or the live network tools.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_firing_alarms",
        "description": "Return every CloudWatch alarm currently in ALARM state (live).",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_service_health",
        "description": "Live health for one service: matching CloudWatch alarms, ELB target-group health, and EC2 status for that service's resources.",
        "input_schema": {
            "type": "object",
            "properties": {"service_id": {"type": "string", "description": "e.g. commonapi, gst, vanilla, arap, edoc, autotax, qa-router"}},
            "required": ["service_id"],
        },
    },
    {
        "name": "find_resource",
        "description": "Search the FULL fleet graph (every EC2 instance auto-discovered from AWS, not just the 7 core services; refreshed on a schedule — the response reports the snapshot age and total node count) by name substring, private IP (e.g. 10.200.10.26), OR EC2 instance id (e.g. i-08c1454a7eaef4742), and return each match with its instance id, private IP, AZ, state, live alarms and target health. Use for ANYTHING that isn't a core service, or to resolve an IP / instance id / role word to a real node — e.g. find_resource('router') lists every router, find_resource('i-08c1454a7eaef4742') names that instance. A zero-match result is a snapshot miss, NOT proof the resource doesn't exist — verify live before concluding absence.",
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "substring of the resource name/label"}},
            "required": ["name"],
        },
    },
    {
        "name": "get_metric",
        "description": "Pull a specific CloudWatch metric datapoint to confirm a trend (e.g. MemoryUtilization for an instance).",
        "input_schema": {
            "type": "object",
            "properties": {
                "namespace": {"type": "string"},
                "metric": {"type": "string"},
                "dimensions": {"type": "object", "description": "e.g. {\"InstanceId\": \"i-0abc\"}"},
                "stat": {"type": "string", "default": "Average"},
                "minutes": {"type": "integer", "default": 60},
            },
            "required": ["namespace", "metric", "dimensions"],
        },
    },
    {
        "name": "present_diagnosis",
        "description": "Terminal tool. Present the final structured diagnosis for the UI. Call exactly once.",
        "input_schema": {
            "type": "object",
            "properties": {
                "service_id": {"type": "string", "description": "The focal service, or null for fleet-wide."},
                "severity": {"type": "string", "enum": ["ok", "watch", "warning", "critical"]},
                "summary": {"type": "string", "description": "1-3 sentence plain-English answer."},
                "path": {
                    "type": "array",
                    "description": "The affected service path, in request order, each node colored by health.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "label": {"type": "string"},
                            "sub": {"type": "string"},
                            "health": {"type": "string", "enum": ["ok", "warn", "crit", "idle"]},
                        },
                        "required": ["label", "health"],
                    },
                },
                "checked": {
                    "type": "array",
                    "description": "Diagnostic steps run, with the finding.",
                    "items": {
                        "type": "object",
                        "properties": {"title": {"type": "string"}, "detail": {"type": "string"}},
                        "required": ["title"],
                    },
                },
                "recommended": {
                    "type": "array",
                    "description": "Recommended next actions (read-only agent — these are suggestions).",
                    "items": {"type": "string"},
                },
                "highlight": {
                    "type": "array",
                    "description": (
                        "Node-name tokens for the MOST-affected resources, most-affected first, "
                        "using the names EXACTLY as they appear in the topology/graph node labels "
                        "(e.g. 'ApiRouter', 'CommonAPI', 'Elasticsearch', 'GST') — NOT New Relic app "
                        "names like 'api-router-prod'. The dashboard uses the first token to highlight "
                        "and zoom the map to the failing nodes, so give the real infra node name of the "
                        "true culprit first (call find_resource if unsure of the exact label)."
                    ),
                    "items": {"type": "string"},
                },
            },
            "required": ["severity", "summary", "path", "checked", "recommended"],
        },
    },
]


TOOLS.append({
    "name": "newrelic_nrql",
    "description": (
        "Run a READ-ONLY NRQL query against New Relic (via NerdGraph) for "
        "application-level APM: per-app/transaction latency, slowest endpoints, "
        "slow database segments, error rate, throughput. NRQL is SQL-like, e.g. "
        "\"SELECT percentile(duration,95)*1000 AS p95_ms FROM Transaction FACET appName SINCE 30 minutes ago LIMIT 20\". "
        "Only SELECT/SHOW queries are allowed. Results are capped at 200 rows (a "
        "'truncated' flag tells you when) — prefer aggregates (FACET, average, "
        "percentile, LIMIT) over raw-row pulls. The response includes the metadata "
        "New Relic actually applied (real time window, facets, event types). To "
        "discover the schema: `SHOW EVENT TYPES`, then "
        "`SELECT keyset() FROM <EventType> SINCE 1 day ago` for its attributes, and "
        "`SELECT uniques(appName) FROM Transaction` for valid WHERE values."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "nrql": {"type": "string", "description": "NRQL query (SELECT/SHOW only)."},
            "account_id": {"type": "integer", "description": f"New Relic account id (default {NR_DEFAULT_ACCOUNT})."},
        },
        "required": ["nrql"],
    },
})


_NRQL_MAX_ROWS = 200          # rows handed back to the model (context guard)
_NRQL_TIMEOUT_S = 90          # NerdGraph-side NRQL timeout (default is too short for heavy queries)


def _nrql(query: str, account_id: int | None = None) -> dict:
    """Read-only NRQL via NerdGraph. Rejects any non-SELECT/SHOW query.

    Returns results (capped at _NRQL_MAX_ROWS, with an explicit truncation flag),
    plus the metadata NerdGraph reports (actual time window, facets, event types)
    so the model knows what it really queried. Retries once on transient failures."""
    key = os.getenv("NEWRELIC_API_KEY", "").strip()
    if not key:
        return {"error": "NEWRELIC_API_KEY is not set"}
    q = (query or "").strip()
    head = q.lstrip("(").lstrip().lower()
    if not (head.startswith("select") or head.startswith("show")):
        return {"error": "refused: only read-only SELECT/SHOW NRQL is permitted"}
    gql = ("query($a:Int!,$q:Nrql!){ actor { account(id:$a){ "
           f"nrql(query:$q, timeout:{_NRQL_TIMEOUT_S}){{ results "
           "metadata { timeWindow { since until } facets eventTypes } } } } }")
    aid = int(account_id or NR_DEFAULT_ACCOUNT)

    j = None
    for attempt in (1, 2):
        try:
            r = httpx.post(NR_GRAPHQL,
                           headers={"Content-Type": "application/json", "API-Key": key},
                           json={"query": gql, "variables": {"a": aid, "q": q}},
                           timeout=_NRQL_TIMEOUT_S + 15)
            if r.status_code >= 500 and attempt == 1:
                continue  # transient NerdGraph hiccup — retry once
            j = r.json()
            break
        except (httpx.TransportError, ValueError) as e:
            if attempt == 2:
                return {"error": f"NerdGraph request failed after retry: {e}"}
        except Exception as e:
            return {"error": str(e)}
    if j is None:
        return {"error": "NerdGraph returned a 5xx twice — try again shortly"}

    if j.get("errors"):
        # Compact: the model needs the message, not the full GraphQL error envelope.
        msgs = [e.get("message", str(e)) for e in j["errors"]]
        return {"error": msgs, "hint": "check event type / attribute names — discover the "
                "schema with `SHOW EVENT TYPES` or `SELECT keyset() FROM <EventType> "
                "SINCE 1 day ago`, then reformulate"}

    block = (((j.get("data") or {}).get("actor") or {}).get("account") or {}).get("nrql") or {}
    rows = block.get("results") or []
    out = {"account_id": aid,
           "results": rows[:_NRQL_MAX_ROWS],
           "row_count": len(rows),
           "metadata": block.get("metadata")}
    if len(rows) > _NRQL_MAX_ROWS:
        out["truncated"] = (f"showing {_NRQL_MAX_ROWS} of {len(rows)} rows — aggregate "
                            "(FACET/average/percentile) or add LIMIT instead of pulling raw rows")
    if not rows:
        out["hint"] = ("0 rows is usually a wrong event type, attribute, appName, or time "
                       "window — NOT 'no data'. Discover what exists with `SHOW EVENT TYPES` "
                       "or `SELECT keyset() FROM <EventType> SINCE 1 day ago`, check "
                       "WHERE-clause values (`SELECT uniques(appName) FROM Transaction`), "
                       "and widen SINCE before concluding anything is unmonitored.")
    elif len(rows) == 1 and all(v in (0, None) for v in rows[0].values()):
        # Aggregates (count/average/…) NEVER return 0 rows — a misspelled event type,
        # attribute, or appName silently comes back as one all-zero/null row instead.
        out["hint"] = ("single all-zero/null row: either genuinely zero, OR a misspelled "
                       "event type / attribute / WHERE value (aggregates never error on "
                       "those — they return 0). If zero is unexpected, verify names with "
                       "`SHOW EVENT TYPES`, `SELECT keyset() FROM <EventType>`, or "
                       "`SELECT uniques(appName) FROM Transaction` before trusting it.")
    return out


def _safe(fn, *a, **k):
    """Run an AWS call, turning any failure (e.g. AccessDenied) into a non-fatal
    marker so one missing permission never 500s the whole diagnosis. The agent
    sees the error and works around it with the signals it *can* read."""
    try:
        return fn(*a, **k)
    except Exception as e:  # botocore ClientError, etc.
        return {"error": str(e)}


def _snapshot_meta(path) -> dict:
    """Freshness of a stored data file, so the model knows how stale the snapshot is
    and can decide to verify live (network MCP tools) instead of trusting it."""
    try:
        m = path.stat().st_mtime
        return {"refreshed_utc": datetime.fromtimestamp(m, tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
                "age_minutes": int((time.time() - m) / 60)}
    except OSError:
        return {}


def _run_tool(name: str, args: dict):
    if name == "get_topology":
        t = topology.load()
        return {"services": [{"id": s["id"], "name": s["name"], "criticality": s["criticality"],
                               "nodes": s["nodes"], "edges": s["edges"]} for s in t["services"]],
                "shared_infra": t["shared_infra"], "known_risks": t["known_risks"],
                "snapshot": _snapshot_meta(topology._DATA),
                "note": "curated map of the 7 core services only — the fleet has many more "
                        "resources; use find_resource (full snapshot) or live network tools"}
    if name == "list_firing_alarms":
        return {"firing": _safe(aws_signals.firing_alarms)}
    if name == "get_service_health":
        sid = args["service_id"]
        sel = topology.selectors(sid)
        return {
            "service_id": sid,
            "alarms": _safe(aws_signals.alarms_matching, sel["ips"]),
            "target_health": _safe(aws_signals.target_health, sel["target_groups"]),
            "instances": _safe(aws_signals.instance_status_by_ip, sel["ips"]),
        }
    if name == "find_resource":
        qy = args["name"].lower()
        hits = []
        nodes = graph.load()["nodes"]
        for n in nodes:
            sel = n.get("selectors", {})
            # match on the label, the private IP, OR the EC2 instance id
            hay = " ".join(str(x) for x in (n["label"], sel.get("instance_id"), sel.get("private_ip")) if x).lower()
            if qy in hay:
                ip, tgs = sel.get("private_ip"), sel.get("target_groups", [])
                hits.append({
                    "label": n["label"], "kind": n.get("kind"),
                    "community": n.get("community_name"),
                    "instance_id": sel.get("instance_id"),
                    "az": sel.get("az"), "state": sel.get("state"), "private_ip": ip,
                    "alarms": _safe(aws_signals.alarms_matching, [ip]) if ip else [],
                    "target_health": _safe(aws_signals.target_health, tgs) if tgs else [],
                })
        out = {"matches": hits[:10], "total": len(hits),
               "snapshot": {**_snapshot_meta(graph._DATA), "fleet_nodes": len(nodes)}}
        if not hits:
            out["hint"] = ("no match in the stored fleet snapshot — this is NOT proof the "
                           "resource doesn't exist. Retry a shorter substring or another "
                           "identity (IP / instance id), and verify LIVE with the network "
                           "topology tools (find the IP/ENI/instance directly in AWS) "
                           "before concluding absence.")
        return out
    if name == "get_metric":
        return _safe(aws_signals.metric_stat,
                     args["namespace"], args["metric"], args.get("dimensions", {}),
                     args.get("stat", "Average"), args.get("minutes", 60))
    if name == "newrelic_nrql":
        return _nrql(args.get("nrql", ""), args.get("account_id"))
    return {"error": f"unknown tool {name}"}


def _agent_tools() -> list[dict]:
    """Our built-in tools plus live MCP tools (CloudWatch + New Relic). The bridge
    decides which upstreams are up, per env config (ENABLE_*/NEWRELIC_API_KEY)."""
    return list(TOOLS) + mcp_bridge.bridge.tool_specs()


def _create(client: Anthropic, messages: list, tools: list, knowledge: bool):
    """One model turn. With `knowledge`, use the beta endpoint + the remote AWS
    Knowledge MCP connector; returns None if that beta call fails so the caller
    can retry once without the connector (keeps the agent working if the account
    lacks MCP-connector beta access)."""
    betas = list(_OAUTH_BETAS)
    tool_list, mcp_servers = tools, None
    if knowledge:
        tool_list = tools + [KNOWLEDGE_TOOLSET]
        mcp_servers = [KNOWLEDGE_MCP]
        betas = betas + [MCP_BETA]
    try:
        if betas:  # OAuth and/or the knowledge connector -> beta endpoint
            kw = dict(model=MODEL, max_tokens=4096, system=SYSTEM,
                      tools=tool_list, messages=messages, betas=betas)
            if mcp_servers:
                kw["mcp_servers"] = mcp_servers
            return client.beta.messages.create(**kw)
        return client.messages.create(
            model=MODEL, max_tokens=4096, system=SYSTEM, tools=tool_list, messages=messages)
    except Exception:
        if knowledge:
            return None
        raise


def diagnose(question: str, max_turns: int = 10) -> dict:
    """Run the agent loop; return the structured diagnosis dict."""
    messages = [{"role": "user", "content": question}]
    client = _anthropic()
    tools = _agent_tools()
    knowledge = ENABLE_KNOWLEDGE
    for _ in range(max_turns):
        resp = _create(client, messages, tools, knowledge)
        if resp is None:  # remote connector failed — drop it and carry on
            knowledge = False
            resp = _create(client, messages, tools, knowledge)
        messages.append({"role": "assistant", "content": resp.content})

        # Server-side MCP (aws-knowledge) tool loop paused — re-send to resume it.
        if resp.stop_reason == "pause_turn":
            continue

        # Only our client-executed tools are type "tool_use"; server-side
        # aws-knowledge calls arrive as mcp_tool_use/result and need no action.
        tool_uses = [b for b in resp.content if b.type == "tool_use"]
        if not tool_uses:
            # Model replied without a tool call — nudge it to finish properly.
            messages.append({"role": "user", "content": "Please finish by calling present_diagnosis."})
            continue

        results = []
        for tu in tool_uses:
            if tu.name == "present_diagnosis":
                return dict(tu.input)
            if mcp_bridge.bridge.handles(tu.name):
                out = mcp_bridge.bridge.call(tu.name, dict(tu.input))
            else:
                out = _run_tool(tu.name, dict(tu.input))
            results.append({
                "type": "tool_result", "tool_use_id": tu.id,
                "content": json.dumps(out, default=str),
            })
        messages.append({"role": "user", "content": results})

    return {
        "severity": "watch",
        "summary": "The agent could not converge on a diagnosis within the step budget. Try a more specific question.",
        "path": [], "checked": [], "recommended": [],
    }


# Words that mark a turn as a diagnosis request (vs. a greeting/meta/thanks). When
# one of these is present and the model answers in prose, we nudge it once to emit
# the structured present_diagnosis card instead.
_DIAG_HINTS = (
    "down", "healthy", "health", "unhealthy", "alert", "alarm", "firing",
    "why", "slow", "latency", "error", "fail", "broken", "issue", "problem",
    "status", "degrad", "outage", "cpu", "memory", "disk", "wrong",
    "spike", "crash", "restart", "throttl", "5xx", "timeout", "diagnos",
)


def _looks_diagnostic(text: str) -> bool:
    t = text.lower()
    return any(h in t for h in _DIAG_HINTS)


def chat(history: list[dict], question: str, max_turns: int = 10) -> tuple[list[dict], dict]:
    """Continue a conversation with memory.

    `history` is the prior Anthropic messages list for this session. Returns
    (updated_messages, reply) where reply is either
        {"kind": "diagnosis", "diagnosis": {...present_diagnosis input...}}
    for a diagnostic question, or
        {"kind": "text", "text": "..."}
    for a conversational turn. The caller persists updated_messages back to the
    session store so the next turn sees this exchange.
    """
    messages = list(history)
    messages.append({"role": "user", "content": question})
    client = _anthropic()
    tools = _agent_tools()
    knowledge = ENABLE_KNOWLEDGE
    diagnostic = _looks_diagnostic(question)
    nudged = False
    for _ in range(max_turns):
        resp = _create(client, messages, tools, knowledge)
        if resp is None:  # remote connector failed — drop it and carry on
            knowledge = False
            resp = _create(client, messages, tools, knowledge)
        messages.append({"role": "assistant", "content": resp.content})

        if resp.stop_reason == "pause_turn":  # server-side MCP loop paused — resume
            continue

        tool_uses = [b for b in resp.content if b.type == "tool_use"]
        if not tool_uses:
            text = "".join(b.text for b in resp.content if b.type == "text").strip()
            # For a clear diagnosis request, nudge once toward the structured card
            # (Haiku tends to answer in prose otherwise). Greetings/meta turns skip
            # this and stay conversational.
            if diagnostic and not nudged:
                nudged = True
                messages.append({"role": "user", "content":
                    "That is a diagnostic question — finish by calling present_diagnosis "
                    "with your structured findings (path, checked, recommended), not prose. "
                    "If it genuinely is not a diagnosis, reply normally."})
                continue
            # Plain text is a valid, conversational answer.
            return messages, {"kind": "text", "text": text or "(no response)"}

        results = []
        diagnosis: dict | None = None
        for tu in tool_uses:
            if tu.name == "present_diagnosis":
                diagnosis = dict(tu.input)
                # Ack it so this tool_use has a matching tool_result in history —
                # otherwise the next turn opens on a dangling tool_use and 400s.
                out = {"ok": True}
            elif mcp_bridge.bridge.handles(tu.name):
                out = mcp_bridge.bridge.call(tu.name, dict(tu.input))
            else:
                out = _run_tool(tu.name, dict(tu.input))
            results.append({
                "type": "tool_result", "tool_use_id": tu.id,
                "content": json.dumps(out, default=str),
            })
        messages.append({"role": "user", "content": results})
        if diagnosis is not None:  # terminal tool — the diagnosis is the answer
            return messages, {"kind": "diagnosis", "diagnosis": diagnosis}

    return messages, {
        "kind": "text",
        "text": "I couldn't converge on an answer within the step budget — try narrowing the question.",
    }
