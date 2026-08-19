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

import json
import os

# The bundled CLI must authenticate via the on-disk subscription login (Opus), NOT a
# raw API key/token (which the API caps to Haiku). Strip them before any query runs.
for _v in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
    os.environ.pop(_v, None)

from claude_agent_sdk import (  # noqa: E402
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
    create_sdk_mcp_server,
    query,
    tool,
)

from . import agent  # reuse TOOLS (schemas), SYSTEM, _run_tool  # noqa: E402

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
        out = agent._run_tool(_name, args or {})
        return {"content": [{"type": "text", "text": json.dumps(out, default=str)}]}

    return tool(name, desc, schema)(handler)


_SRE_SERVER = create_sdk_mcp_server(
    name="sre", version="1.0.0", tools=[_make_tool(s) for s in agent.TOOLS])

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

# The SDK namespaces tools as mcp__<server>__<tool>; tell the model where things live.
SDK_SYSTEM = agent.SYSTEM + """

TOOL NAMESPACES (Agent SDK): your tools are prefixed by their server.
- SRE tools -> mcp__sre__<name>: get_topology, list_firing_alarms, get_service_health, find_resource, get_metric, newrelic_nrql, present_diagnosis.
- CloudWatch tools -> mcp__cloudwatch__<name>: get_active_alarms, get_alarm_history, get_metric_data, analyze_metric, describe_log_groups, analyze_log_group, execute_log_insights_query, and related. Use these where the guidance above says "cw_...".
- AWS Knowledge tools -> mcp__aws_knowledge__<name>: search and read OFFICIAL AWS documentation / best-practices / API references (read-only, public). Use to confirm what a service error or metric means, check service limits/quotas, or ground a remediation in AWS guidance — cite the doc when you rely on it. This is reference knowledge, NOT the customer's live infra; never treat doc examples as facts about this fleet.
- Pricing tools -> mcp__pricing__<name>: AWS list-price lookups and cost estimates (public pricing data). Use for "what does X cost" and to model the cost of a proposed change (a different instance type, region, or size).
- Billing / cost tools -> mcp__billing__<name>: THIS account's real spend and cost optimization — Cost Explorer (get_cost_and_usage, get_cost_forecast, get_anomalies, get_dimension_values), Savings-Plan/RI recommendations, Compute Optimizer rightsizing/idle recs (get_ec2_instance_recommendations, get_idle_recommendations, get_ebs_volume_recommendations), and Budgets. Read-only. NOTE: this is a MEMBER account (Org payer = 590183780661), so account-level cost/usage/rightsizing work here, but ORG-WIDE Savings-Plan *purchase* recommendations may return empty and require the payer account — say so rather than implying there's nothing to optimize.
- Network tools -> mcp__network__<name>: LIVE network topology and connectivity tracing for THIS account (read-only). Start with get_path_trace_methodology for any "can A reach B / why is traffic blocked" question, then: find_ip_address, get_eni_details, list_vpcs, get_vpc_network (routes/SGs/NACLs/IGW/NAT/endpoints), list_transit_gateways, get_tgw, get_tgw_routes, get_all_tgw_routes, list_tgw_peerings, detect_tgw_inspection, list_vpn_connections. CAVEATS: (1) flow-log tools (get_vpc_flow_logs, get_tgw_flow_logs) query CloudWatch Logs only, but this account delivers flow logs to S3 — an empty result there means "not queryable via this tool", NEVER "no traffic"; use route/SG/NACL analysis instead. (2) Cloud WAN (cwan_*/list_core_networks) and Network Firewall (firewall) tools will fail or return nothing — those services are not used in this account; don't retry them.
- Grafana tools -> mcp__grafana__<name>: the team's Grafana + Prometheus/Loki stack (read-only). search_dashboards / get_dashboard_by_uid for existing dashboards; list_datasources then query_prometheus / query_loki_logs to run PromQL/LogQL against the live datasources; list_alert_rules / get_alert_rule_by_uid for Grafana-managed alerts. Prometheus metrics here are app/host-level telemetry that may not exist in CloudWatch or New Relic — check dashboards first to learn which metrics matter. Empty query result = wrong metric/label names — list metric names or datasources, reformulate; never conclude "not monitored".
You have NO shell/file tools — reason only from these read-only tools."""

_ALLOWED = ["mcp__sre__*", "mcp__cloudwatch__*", "mcp__aws_knowledge__*",
            "mcp__pricing__*", "mcp__billing__*", "mcp__network__*", "mcp__grafana__*"]


async def run(question: str, resume: str | None = None) -> tuple[dict, str | None]:
    """Run one turn on the Agent SDK. Returns (reply, sdk_session_id).

    reply is {"kind":"diagnosis","diagnosis":{...}} or {"kind":"text","text":"..."}.
    Pass the returned session id back as `resume` to continue the conversation.
    """
    opts = ClaudeAgentOptions(
        model=MODEL,
        system_prompt=SDK_SYSTEM,
        mcp_servers=_MCP_SERVERS,
        allowed_tools=_ALLOWED,
        tools=[],                       # disable all built-in tools (read-only agent)
        permission_mode="bypassPermissions",
        effort=EFFORT,
        max_turns=14,
        resume=resume,
    )

    diagnosis: dict | None = None
    result_text: str | None = None
    session_id: str | None = resume

    async for msg in query(prompt=question, options=opts):
        if isinstance(msg, AssistantMessage):
            for block in msg.content:
                if isinstance(block, ToolUseBlock) and block.name.endswith("present_diagnosis"):
                    diagnosis = dict(block.input)
                elif isinstance(block, TextBlock):
                    result_text = (result_text or "") + block.text
        elif isinstance(msg, ResultMessage):
            session_id = getattr(msg, "session_id", None) or session_id
            if getattr(msg, "result", None):
                result_text = msg.result

    if diagnosis is not None:
        return {"kind": "diagnosis", "diagnosis": diagnosis}, session_id
    return {"kind": "text", "text": (result_text or "").strip() or "(no response)"}, session_id
