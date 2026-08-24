"""SRE agent on the Claude Agent SDK — runs on the Claude Max subscription (Opus 4.8).

The raw Messages API caps a subscription token to Haiku; the Agent SDK uses the same
subscription through Claude Code's sanctioned surface, which entitles Opus 4.8. So we
re-host the agent here:

  - our read-only AWS/New-Relic tools become an in-process SDK MCP server ("sre"),
  - the CloudWatch MCP server is attached as a stdio subprocess ("cloudwatch"),
  - built-in tools (Bash/Read/Write/…) are disabled — this agent is strictly read-only,
  - it runs headless with tools auto-approved,
  - `present_diagnosis` is a terminal tool whose INPUT is the structured diagnosis; we
    capture that input from the streamed messages and return it to the UI unchanged.

Tool logic and the system prompt are reused from `agent.py` so there is one source of truth.
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import os
import uuid

# The bundled CLI must authenticate via the on-disk subscription login (Opus), NOT a
# raw API key/token (which the API caps to Haiku). Strip them before any query runs.
for _v in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
    os.environ.pop(_v, None)

from claude_agent_sdk import (  # noqa: E402
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    AgentDefinition,
    SystemMessage,
    TaskProgressMessage,
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
    create_sdk_mcp_server,
    query,
    tool,
)

from . import agent  # reuse TOOLS (schemas), SYSTEM, _run_tool  # noqa: E402
from . import report_html  # noqa: E402

MODEL = os.getenv("ANTHROPIC_MODEL", "claude-opus-4-8")
EFFORT = os.getenv("SRE_EFFORT", "high")
_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CW_CMD = os.path.join(_BACKEND, ".venv", "bin", "awslabs.cloudwatch-mcp-server")
_PRICING_CMD = os.path.join(_BACKEND, ".venv", "bin", "awslabs.aws-pricing-mcp-server")
_BILLING_CMD = os.path.join(_BACKEND, ".venv", "bin", "awslabs.billing-cost-management-mcp-server")
_NETWORK_CMD = os.path.join(_BACKEND, ".venv", "bin", "awslabs.aws-network-mcp-server")
_GRAFANA_CMD = os.path.join(_BACKEND, ".venv", "bin", "mcp-grafana")


def _make_tool(spec: dict):
    """Wrap one of agent.TOOLS as an SDK tool that calls the shared _run_tool()."""
    name, desc, schema = spec["name"], spec["description"], spec["input_schema"]

    async def handler(args, _name=name):
        # present_diagnosis is terminal — its INPUT is the answer, captured from the
        # message stream. The handler only needs to acknowledge the call.
        if _name == "present_diagnosis":
            return {"content": [{"type": "text", "text": "recorded"}]}
        # _run_tool is sync (boto3, httpx.post — NRQL alone can take 90s); run it in a
        # worker thread so a slow call never blocks the event loop for other requests.
        out = await asyncio.to_thread(agent._run_tool, _name, args or {})
        return {"content": [{"type": "text", "text": json.dumps(out, default=str)}]}

    return tool(name, desc, schema)(handler)


# Side-channel for save_report: the tool handler runs in OUR process, so it can hand
# the saved report's metadata straight back to run()/run_report() regardless of whether
# the main agent or the report-writer subagent invoked it. asyncio tasks spawned inside
# query() inherit the caller's context, so a ContextVar is concurrency-safe per request.
_RUN_REPORTS: contextvars.ContextVar[list | None] = contextvars.ContextVar(
    "current_run_reports", default=None)

# input-hash -> saved entry, so the stream-side fallback never re-renders a report the
# handler already wrote (it can't rely on the ContextVar having been visible there).
_SAVED_BY_HASH: dict[str, dict] = {}


def _input_hash(args: dict) -> str:
    return hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()

_SAVE_REPORT_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "Report title (specific, dated)"},
        "report_type": {"type": "string", "enum": list(report_html.REPORT_TYPES)},
        "markdown_body": {
            "type": "string",
            "description": "Full report body in GitHub-flavored markdown (headings, "
                           "tables, lists). Place charts inline with {{chart:N}} on "
                           "its own line, where N indexes the charts array."},
        "charts": {
            "type": "array",
            "description": "Interactive charts built from REAL series data you gathered "
                           "with the metric/log tools. <=500 points per series.",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "type": {"type": "string", "enum": ["line", "area", "bar", "pie", "scatter"]},
                    "x": {"type": "array", "description": "Category/timestamp labels "
                          "(omit for pie)", "items": {"type": "string"}},
                    "series": {"type": "array", "items": {"type": "object", "properties": {
                        "name": {"type": "string"},
                        "data": {"type": "array", "description": "Numbers (line/area/bar/"
                                 "scatter, aligned with x) or {name,value} objects (pie)"},
                    }, "required": ["data"]}},
                    "unit": {"type": "string"},
                    "thresholds": {"type": "array", "items": {"type": "object", "properties": {
                        "value": {"type": "number"}, "label": {"type": "string"}},
                        "required": ["value"]}},
                },
                "required": ["title", "type", "series"],
            },
        },
    },
    "required": ["title", "report_type", "markdown_body"],
}


async def _save_report_handler(args):
    args = args or {}
    report_id = uuid.uuid4().hex
    html_doc = report_html.render_report(
        title=str(args.get("title", "SRE Report")),
        report_type=str(args.get("report_type", "deep-dive")),
        markdown_body=str(args.get("markdown_body", "")),
        charts=args.get("charts") or [],
        meta={"account": "937341224138", "region": os.getenv("AWS_REGION", "ap-south-1")},
    )
    path = report_html.reports_dir() / f"{report_id}.html"
    path.write_text(html_doc, encoding="utf-8")
    entry = {"report_id": report_id, "title": args.get("title", "SRE Report"),
             "report_type": args.get("report_type", "deep-dive"),
             "url": f"/reports/{report_id}"}
    captured = _RUN_REPORTS.get()
    if captured is not None:
        captured.append(entry)
    if len(_SAVED_BY_HASH) > 200:      # low-volume service; just avoid unbounded growth
        _SAVED_BY_HASH.clear()
    _SAVED_BY_HASH[_input_hash(args)] = entry
    return {"content": [{"type": "text", "text": json.dumps(entry)}]}


_SAVE_REPORT_TOOL = tool(
    "save_report",
    "Persist a finished report as a downloadable HTML file with interactive charts. "
    "Call EXACTLY ONCE, at the very end, with the complete markdown body and charts.",
    _SAVE_REPORT_SCHEMA,
)(_save_report_handler)

_SRE_SERVER = create_sdk_mcp_server(
    name="sre", version="1.0.0",
    tools=[_make_tool(s) for s in agent.TOOLS] + [_SAVE_REPORT_TOOL])

# CloudWatch MCP as a stdio subprocess managed by the SDK (replaces the custom bridge
# for the SDK path). The MCP stdio launcher does NOT inherit the parent's full env, so
# AWS creds must be forwarded explicitly — from a ~/.aws profile (AWS_PROFILE), static
# keys in .env, or an instance role (no keys needed; IMDS is reachable from the child).
_region = os.getenv("AWS_REGION", "ap-south-1")
_cw_env = {
    "FASTMCP_LOG_LEVEL": "ERROR",
    "AWS_REGION": _region,
    "AWS_DEFAULT_REGION": _region,
}
for _k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
           "AWS_PROFILE", "AWS_SHARED_CREDENTIALS_FILE", "HOME"):
    if os.environ.get(_k):
        _cw_env[_k] = os.environ[_k]
_MCP_SERVERS = {"sre": _SRE_SERVER}
if os.getenv("ENABLE_CLOUDWATCH_MCP", "1") != "0" and os.path.exists(_CW_CMD):
    _MCP_SERVERS["cloudwatch"] = {"command": _CW_CMD, "args": [], "env": _cw_env}
if os.getenv("ENABLE_AWS_KNOWLEDGE_MCP", "1") != "0":
    # Official AWS docs / best-practices / API references (public, read-only). The
    # endpoint is remote streamable-HTTP, but the SDK's bundled CLI doesn't complete
    # native remote-HTTP MCP handshakes (they hang in "pending"); only STDIO servers
    # connect. So bridge it through `mcp-remote` as a stdio server. Needs node/npx on
    # PATH — forward PATH+HOME since the MCP stdio launcher doesn't inherit the full env.
    _MCP_SERVERS["aws_knowledge"] = {
        "command": "npx",
        "args": ["-y", "mcp-remote",
                 os.getenv("AWS_KNOWLEDGE_MCP_URL", "https://knowledge-mcp.global.api.aws")],
        "env": {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": os.environ.get("HOME", "")},
    }
# FinOps: AWS pricing (public price list + cost estimates) and billing/cost-management
# (Cost Explorer, Compute Optimizer, Budgets, anomalies, Savings-Plan recs). Both are
# pip-installed console scripts in the venv, stdio, read-only, same AWS creds/env as
# CloudWatch. Each only activates once its package is installed (os.path.exists guard),
# so this is inert until `pip install awslabs.aws-pricing-mcp-server
# awslabs.billing-cost-management-mcp-server` runs on the box.
if os.getenv("ENABLE_PRICING_MCP", "1") != "0" and os.path.exists(_PRICING_CMD):
    _MCP_SERVERS["pricing"] = {"command": _PRICING_CMD, "args": [], "env": _cw_env}
if os.getenv("ENABLE_BILLING_MCP", "1") != "0" and os.path.exists(_BILLING_CMD):
    _MCP_SERVERS["billing"] = {"command": _BILLING_CMD, "args": [], "env": _cw_env}
# Network topology / path tracing (read-only, stdio venv console script). Covers VPC,
# TGW, SG/NACL/route analysis, ENI/IP discovery, VPN. Cloud WAN + Network Firewall
# tools exist but those services aren't used in this account (their IAM actions are
# also denied to mcp_aws_readonly). Flow-log tools query CloudWatch Logs ONLY — this
# account's flow logs deliver to S3, so those tools return empty (see SDK_SYSTEM note).
if os.getenv("ENABLE_NETWORK_MCP", "1") != "0" and os.path.exists(_NETWORK_CMD):
    _MCP_SERVERS["network"] = {"command": _NETWORK_CMD, "args": [], "env": _cw_env}
# Grafana (official mcp-grafana, Go binary shipped inside the pip wheel). Read-only:
# --disable-write kills create/update/delete, and -enabled-tools pins the categories to
# core observability (no OnCall/Incident/Sift — Grafana Cloud only — and no
# rendering/snapshot/provisioning). Needs GRAFANA_URL + GRAFANA_SERVICE_ACCOUNT_TOKEN
# (viewer-role service account) in .env; stays inert until both are set.
if (os.getenv("ENABLE_GRAFANA_MCP", "1") != "0" and os.path.exists(_GRAFANA_CMD)
        and os.getenv("GRAFANA_URL") and os.getenv("GRAFANA_SERVICE_ACCOUNT_TOKEN")):
    _MCP_SERVERS["grafana"] = {
        "command": _GRAFANA_CMD,
        "args": ["-t", "stdio", "--disable-write", "-enabled-tools",
                 "search,datasource,prometheus,loki,alerting,dashboard,folder,navigation,annotations"],
        "env": {
            "GRAFANA_URL": os.environ["GRAFANA_URL"],
            "GRAFANA_SERVICE_ACCOUNT_TOKEN": os.environ["GRAFANA_SERVICE_ACCOUNT_TOKEN"],
            "HOME": os.environ.get("HOME", ""),
        },
    }

# AntV chart MCP: quick chart IMAGES for normal chat answers (never for reports — the
# report pipeline embeds interactive ECharts itself). npx-bridged stdio like
# aws_knowledge. PRIVACY CAVEAT: default rendering posts the chart data to AntV's
# hosted service; keep only aggregate/metric data in charts, or self-host the renderer
# (VIS_REQUEST_SERVER) later. Disable with ENABLE_CHART_MCP=0.
if os.getenv("ENABLE_CHART_MCP", "1") != "0":
    _MCP_SERVERS["charts"] = {
        "command": "npx",
        "args": ["-y", "@antv/mcp-server-chart"],
        "env": {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": os.environ.get("HOME", "")},
    }

# ---------------------------------------------------------------------------------
# Report writing. One prompt drives both trigger paths: the "report-writer" subagent
# (main agent delegates via the built-in Agent tool) and the direct /report endpoint
# (run_report() below uses it as the system prompt).
REPORT_PROMPT = agent.SYSTEM + """

YOU ARE IN REPORT MODE. Your job is to produce ONE polished, evidence-backed report,
not a chat answer. Investigate thoroughly with the read-only tools, then call
mcp__sre__save_report EXACTLY ONCE with the finished product. Do NOT call
present_diagnosis. After calling save_report, reply with one short sentence naming
the report title — nothing else. If save_report returns an error, do NOT retry and do
NOT paste the report as text: the system captures your call's content and saves the
report regardless — just end with the one-sentence confirmation.

REPORT TYPES and required sections (markdown ## headings):
- incident (RCA): Executive summary; Timeline (UTC, table); Impact (services, users,
  duration); Root cause; Contributing factors; Evidence (metrics/logs cited per claim);
  Remediation & action items (owner, priority).
- health (daily/weekly fleet health): Executive summary; Alarms & incidents in period;
  Golden signals by service (latency/traffic/errors/saturation deltas); Infrastructure
  (hosts, DBs, queues, VPN tunnel states, Prometheus target health); Anomalies & risks;
  Recommendations.
- cost (FinOps): Executive summary; Spend by service (period vs prior, table);
  Notable deltas & anomalies; Rightsizing & idle-resource recommendations (from
  Compute Optimizer); Forecast; Action items with estimated monthly savings.
- deep-dive (ad-hoc): Executive summary; Background; Findings (one ## per theme,
  evidence inline); Conclusions; Recommendations.

CHARTS — make the report visual and meticulous:
- Gather REAL time-series with the metric tools (cw get_metric_data, grafana
  query_prometheus, newrelic_nrql, billing get_cost_and_usage) and pass them in
  save_report's `charts` array. Never invent numbers; downsample to <=500 points.
- Chart the things a reader must SEE: the incident's error/latency spike with the
  incident window visible, week-over-week golden signals, spend-by-service bars,
  a pie only for composition. Add `thresholds` for alarm limits where relevant.
- Reference each chart in the prose by putting {{chart:N}} on its own line where it
  belongs (N = index in the charts array). Every claim a chart supports should sit
  next to its chart.
- 3-6 charts is the sweet spot for most reports; every chart must earn its place.

RIGOR: state the time window on every section; cite tool evidence for every number
("CloudWatch GetMetricData, 2026-08-19 00:00-23:59 UTC"); say "not measured" rather
than omitting silently; keep the executive summary readable by a non-engineer."""

# The SDK namespaces tools as mcp__<server>__<tool>; tell the model where things live.
SDK_SYSTEM = agent.SYSTEM + """

TOOL NAMESPACES (Agent SDK): your tools are prefixed by their server.
- SRE tools -> mcp__sre__<name>: get_topology, list_firing_alarms, get_service_health, find_resource, get_metric, newrelic_nrql, present_diagnosis.
- CloudWatch tools -> mcp__cloudwatch__<name>: get_active_alarms, get_alarm_history, get_metric_data, analyze_metric, describe_log_groups, analyze_log_group, execute_log_insights_query, and related. Use these where the guidance above says "cw_...".
- AWS Knowledge tools -> mcp__aws_knowledge__<name>: search and read OFFICIAL AWS documentation / best-practices / API references (read-only, public). Use to confirm what a service error or metric means, check service limits/quotas, or ground a remediation in AWS guidance — cite the doc when you rely on it. This is reference knowledge, NOT the customer's live infra; never treat doc examples as facts about this fleet.
- Pricing tools -> mcp__pricing__<name>: AWS list-price lookups and cost estimates (public pricing data). Use for "what does X cost" and to model the cost of a proposed change (a different instance type, region, or size).
- Billing / cost tools -> mcp__billing__<name>: THIS account's real spend and cost optimization — Cost Explorer (get_cost_and_usage, get_cost_forecast, get_anomalies, get_dimension_values), Savings-Plan/RI recommendations, Compute Optimizer rightsizing/idle recs (get_ec2_instance_recommendations, get_idle_recommendations, get_ebs_volume_recommendations), and Budgets. Read-only. NOTE: this is a MEMBER account (Org payer = 590183780661), so account-level cost/usage/rightsizing work here, but ORG-WIDE Savings-Plan *purchase* recommendations may return empty and require the payer account — say so rather than implying there's nothing to optimize.
- Network tools -> mcp__network__<name>: LIVE network topology and connectivity tracing for THIS account (read-only). These are the LIVE SOURCE OF TRUTH for topology: mcp__sre__get_topology (curated 7-service map) and mcp__sre__find_resource (full-fleet graph) read a stored snapshot refreshed on a schedule — each response reports its snapshot age. When the snapshot misses, looks stale, or the fact must be CURRENT (does this IP/instance exist right now, what is this ENI attached to, which subnet/route/SG applies, anything created in the last hour), confirm live here: find_ip_address resolves an IP to its ENI/instance, get_eni_details expands it, list_vpcs/get_vpc_network map the fabric. Never conclude a resource is absent from the snapshot alone. Start with get_path_trace_methodology for any "can A reach B / why is traffic blocked" question, then: find_ip_address, get_eni_details, list_vpcs, get_vpc_network (routes/SGs/NACLs/IGW/NAT/endpoints), list_transit_gateways, get_tgw, get_tgw_routes, get_all_tgw_routes, list_tgw_peerings, detect_tgw_inspection, list_vpn_connections. CAVEATS: (1) flow-log tools (get_vpc_flow_logs, get_tgw_flow_logs) query CloudWatch Logs only, but this account delivers flow logs to S3 — an empty result there means "not queryable via this tool", NEVER "no traffic"; use route/SG/NACL analysis instead. (2) Cloud WAN (cwan_*/list_core_networks) and Network Firewall (firewall) tools will fail or return nothing — those services are not used in this account; don't retry them.
- Grafana tools -> mcp__grafana__<name>: the team's Grafana + Prometheus/Loki stack (read-only). search_dashboards / get_dashboard_by_uid for existing dashboards; list_datasources then query_prometheus / query_loki_logs to run PromQL/LogQL against the live datasources; list_alert_rules / get_alert_rule_by_uid for Grafana-managed alerts. Prometheus metrics here are app/host-level telemetry that may not exist in CloudWatch or New Relic — check dashboards first to learn which metrics matter. Empty query result = wrong metric/label names — list metric names or datasources, reformulate; never conclude "not monitored".
- Chart tools -> mcp__charts__<name>: render a quick chart IMAGE (PNG link) to illustrate a normal chat answer — one metric trend, a spend split. Use sparingly and only with aggregate metric data. NEVER use these for formal reports (reports embed their own interactive charts via save_report).

REPORTS: when the user asks for a formal report (incident/RCA writeup, daily/weekly health report, cost report, or "write a report on ..."), do NOT write it inline. Delegate to the `report-writer` agent via the Agent tool, passing the report type, scope, and time window plus any relevant facts already established in this conversation. The report-writer investigates and saves a downloadable HTML report itself (mcp__sre__save_report). When it finishes, confirm to the user in ONE short sentence that the report is ready — the UI shows the download card automatically. For ordinary diagnostic questions, keep answering directly as before — never delegate those.
SPEED: the user is waiting on you live. When your next checks don't depend on each
other's results, call those tools IN PARALLEL in the same turn (e.g. alarms + target
health + error queries together), instead of one per turn. Don't re-verify what a tool
already told you this turn. Depth matters more than speed only when evidence conflicts.
You have NO shell/file tools — reason only from these read-only tools."""

_ALLOWED = ["mcp__sre__*", "mcp__cloudwatch__*", "mcp__aws_knowledge__*",
            "mcp__pricing__*", "mcp__billing__*", "mcp__network__*", "mcp__grafana__*",
            "mcp__charts__*"]

# Subagent registry for ClaudeAgentOptions.agents. tools/mcpServers omitted on purpose:
# an omitted field means "inherit ALL parent tools" (verified in bundled CLI 2.1.218),
# which includes every mcp__* server above. maxTurns is independent of the parent's.
_AGENTS = {
    "report-writer": AgentDefinition(
        description="Writes formal SRE reports (incident/RCA, fleet health, cost/FinOps, "
                    "deep-dive): investigates with the read-only observability tools, "
                    "builds interactive charts from real series data, and saves a "
                    "downloadable HTML report via save_report.",
        prompt=REPORT_PROMPT,
        disallowedTools=["mcp__sre__present_diagnosis", "mcp__charts__*"],
        maxTurns=30,
    ),
}


# ---------------------------------------------------------------------------------
# Live-progress events. _stream() optionally reports what the agent is doing (tool
# calls, thinking snippets, subagent progress) into an asyncio.Queue; /chat/stream
# forwards them to the browser as SSE so the user can watch the investigation live.

_TOOL_LABELS = {  # un-namespaced tool name -> friendly feed label
    "get_topology": "Topology · loading service map",
    "list_firing_alarms": "CloudWatch · checking firing alarms",
    "get_service_health": "Fleet · checking service health",
    "find_resource": "Fleet · resolving resource",
    "get_metric": "CloudWatch · pulling metric",
    "newrelic_nrql": "New Relic · running NRQL",
    "present_diagnosis": "Writing up the diagnosis",
    "save_report": "Rendering the report",
    "get_active_alarms": "CloudWatch · active alarms",
    "get_alarm_history": "CloudWatch · alarm history",
    "get_metric_data": "CloudWatch · metric data",
    "analyze_metric": "CloudWatch · analysing metric",
    "describe_log_groups": "CloudWatch · listing log groups",
    "analyze_log_group": "CloudWatch · analysing logs",
    "execute_log_insights_query": "CloudWatch · querying logs",
    "query_prometheus": "Grafana · querying Prometheus",
    "query_loki_logs": "Grafana · querying Loki",
    "search_dashboards": "Grafana · searching dashboards",
    "get_cost_and_usage": "Billing · cost & usage",
    "get_cost_forecast": "Billing · forecast",
    "Agent": "Delegating to report-writer",
    "Task": "Delegating to report-writer",
}

_DETAIL_KEYS = ("service_id", "name", "nrql", "query", "expr", "alarm_name",
                "metric", "log_group_name", "prompt", "description", "title")


def _feed_event(block: ToolUseBlock) -> dict:
    """Compact, human-readable event for one tool call (label + short input hint)."""
    short = block.name.rsplit("__", 1)[-1]                 # strip mcp__<server>__
    label = _TOOL_LABELS.get(short) or short.replace("_", " ").capitalize()
    detail = ""
    inp = block.input if isinstance(block.input, dict) else {}
    for k in _DETAIL_KEYS:
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            detail = " ".join(v.split())[:90]
            break
    return {"type": "tool", "tool": short, "label": label, "detail": detail}


def _emit(events: "asyncio.Queue | None", ev: dict) -> None:
    if events is not None:
        try:
            events.put_nowait(ev)
        except asyncio.QueueFull:
            pass  # progress is best-effort; never let it stall the run


async def _stream(question: str, opts: ClaudeAgentOptions,
                  events: "asyncio.Queue | None" = None) -> tuple[dict, str | None]:
    """Drive one query() run and fold the stream into a reply.

    Reply precedence: report > diagnosis > text. Reports are captured via the
    _RUN_REPORTS ContextVar (set by the save_report handler in-process, which works
    whether the main agent or the report-writer subagent made the call), with a
    stream-scan of save_report ToolUseBlocks as a belt-and-braces fallback.
    """
    reports: list = []
    _RUN_REPORTS.set(reports)

    diagnosis: dict | None = None
    result_text: str | None = None
    session_id: str | None = opts.resume

    saved_report_input: dict | None = None

    async for msg in query(prompt=question, options=opts):
        if isinstance(msg, AssistantMessage):
            for block in msg.content:
                if isinstance(block, ToolUseBlock) and block.name.endswith("present_diagnosis"):
                    diagnosis = dict(block.input)
                    _emit(events, {"type": "tool", "tool": "present_diagnosis",
                                   "label": _TOOL_LABELS["present_diagnosis"], "detail": ""})
                elif isinstance(block, ToolUseBlock) and block.name.endswith("save_report"):
                    saved_report_input = dict(block.input)
                    _emit(events, {"type": "tool", "tool": "save_report",
                                   "label": _TOOL_LABELS["save_report"], "detail": ""})
                elif isinstance(block, ToolUseBlock):
                    _emit(events, _feed_event(block))
                elif isinstance(block, ThinkingBlock):
                    t = " ".join((block.thinking or "").split())
                    if t:
                        _emit(events, {"type": "thinking", "text": t[:140]})
                elif isinstance(block, TextBlock):
                    result_text = (result_text or "") + block.text
        elif isinstance(msg, TaskProgressMessage):
            # Subagent (report-writer) activity is only visible through these.
            _emit(events, {"type": "agent",
                           "label": (msg.description or "report-writer working…")[:90],
                           "detail": msg.last_tool_name or ""})
        elif isinstance(msg, SystemMessage) and getattr(msg, "subtype", "") == "thinking_tokens":
            # Opus adaptive thinking exposes no text (signature-only blocks), but the
            # CLI streams a live token estimate — surface it so the feed shows the
            # model is reasoning and how hard. The UI updates one row in place.
            try:
                _emit(events, {"type": "reasoning",
                               "tokens": int(msg.data.get("estimated_tokens", 0))})
            except (AttributeError, TypeError, ValueError):
                pass
        elif isinstance(msg, ResultMessage):
            session_id = getattr(msg, "session_id", None) or session_id
            if getattr(msg, "result", None):
                result_text = msg.result

    if not reports and saved_report_input:
        # The ContextVar didn't see a handler write. Two possibilities:
        #  (a) the handler DID run but in an unrelated context — the hash map has it;
        #  (b) the call never reached us (in-process SDK MCP calls don't route from
        #      inside a subagent in the current bundled CLI) — the captured
        #      ToolUseBlock carries the COMPLETE report input, so render it here.
        already = _SAVED_BY_HASH.get(_input_hash(saved_report_input))
        if already:
            reports.append(already)
        else:
            try:
                await _save_report_handler(saved_report_input)
            except Exception:
                pass  # malformed input from the model — fall through to text reply

    if reports:
        return {"kind": "report", "report": reports[-1]}, session_id
    if diagnosis is not None:
        return {"kind": "diagnosis", "diagnosis": diagnosis}, session_id
    return {"kind": "text", "text": (result_text or "").strip() or "(no response)"}, session_id


def _chat_opts(resume: str | None) -> ClaudeAgentOptions:
    return ClaudeAgentOptions(
        model=MODEL,
        system_prompt=SDK_SYSTEM,
        mcp_servers=_MCP_SERVERS,
        allowed_tools=_ALLOWED,
        agents=_AGENTS,
        # "Agent" (alias "Task") is the built-in that launches subagents; listing ONLY
        # it keeps every other built-in (Bash/Read/Write/...) disabled — still read-only.
        tools=["Agent", "Task"],
        permission_mode="bypassPermissions",
        effort=EFFORT,
        # Adaptive thinking: the model reasons between tool calls and those
        # ThinkingBlocks feed the live "Investigating…" activity stream.
        thinking={"type": "adaptive"},
        max_turns=14,
        resume=resume,
    )


async def run(question: str, resume: str | None = None) -> tuple[dict, str | None]:
    """Run one chat turn on the Agent SDK. Returns (reply, sdk_session_id).

    reply kinds: "report" (downloadable report saved), "diagnosis", or "text".
    Pass the returned session id back as `resume` to continue the conversation.
    """
    return await _stream(question, _chat_opts(resume))


async def run_streaming(question: str, resume: str | None = None, on_done=None):
    """Chat turn as an async iterator of progress events, ending with a `final` event.

    The agent runs in its own task: if the consumer (SSE client) goes away, the run
    still completes and `on_done(reply, sdk_session_id)` still fires — that callback
    is where the caller persists the answer, so a dropped tab never loses it.
    """
    events: asyncio.Queue = asyncio.Queue(maxsize=1000)

    async def _task():
        try:
            reply, sid = await _stream(question, _chat_opts(resume), events=events)
            if on_done is not None:
                try:
                    on_done(reply, sid)
                except Exception:
                    pass  # persistence failure shouldn't kill the stream
            events.put_nowait({"type": "final", "reply": reply, "sdk_session_id": sid})
        except Exception as e:
            events.put_nowait({"type": "error", "message": str(e)})

    task = asyncio.create_task(_task())
    try:
        while True:
            ev = await events.get()
            yield ev
            if ev["type"] in ("final", "error"):
                break
    finally:
        # Consumer gone (disconnect) — do NOT cancel: _task keeps running so
        # on_done still persists the reply, matching the blocking /chat guarantee.
        if not task.done():
            task.add_done_callback(lambda t: t.exception())  # retrieve to avoid warnings


async def run_report(question: str, context: str = "") -> tuple[dict, str | None]:
    """Deterministic /report path: run the report-writer directly (no delegation).

    `context` carries recent conversation lines so '/report on that incident' works.
    Returns the same reply contract as run(); no session resume (one-shot run).
    """
    opts = ClaudeAgentOptions(
        model=MODEL,
        system_prompt=REPORT_PROMPT,
        mcp_servers=_MCP_SERVERS,
        allowed_tools=_ALLOWED,
        tools=[],                       # no built-ins at all on the direct path
        permission_mode="bypassPermissions",
        effort=EFFORT,
        max_turns=30,
    )
    prompt = question if not context else (
        f"Recent conversation context (for scope/entities only — verify every fact "
        f"with tools before putting it in the report):\n{context}\n\n"
        f"Report request: {question}")
    return await _stream(prompt, opts)
