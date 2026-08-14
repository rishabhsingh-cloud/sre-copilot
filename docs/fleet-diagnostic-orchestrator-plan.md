# Plan: Fleet diagnostic orchestrator for the SRE copilot

## Context

Today the copilot observes the fleet only through **AWS APIs** (CloudWatch metrics/logs/alarms, target-group + instance health) plus static topology/inventory JSON. That answers *what* and *where* — but not *why* from the host's own vantage (a service's `systemctl status`, the last 50 error lines in its journal, disk/memory pressure, which process is pegging CPU). The recent effort to expose the dashboard also showed the network reality: opening inbound ports/keys per host is painful and firewall-gated, so any per-host reach should **not** depend on inbound connectivity.

This plan adds a **hierarchical orchestrator → per-host executor** capability: the existing single Opus agent (orchestrator, all reasoning stays central) can run a **fixed catalog of read-only diagnostics** across instances it selects by platform/name/id, and reason over the aggregated results. Scope is **read-only only** (confirmed) — the tool can never change anything on any host.

**Deferred decision (team):** the mechanism that actually runs a command on a host is not yet locked — options are AWS SSM Run Command (recommended v1), an LLM subagent per host, or a custom read-only daemon over the existing Redpanda broker. The plan isolates this behind a `FleetExecutor` interface so the choice can change without touching the rest. **v1 implements the SSM executor** (SSM agent already confirmed running on the box; no ports, no keys, IAM-scoped, audited in CloudTrail).

## Architecture

```
copilot agent (orchestrator, central reasoning)
   └─ mcp__sre__run_fleet_diagnostic(check, target)      ← new read-only tool
        ├─ target resolver      → instance_ids   (reuse graph.load())
        ├─ diagnostic catalog   → fixed safe command string (enum, never model-supplied shell)
        ├─ FleetExecutor.run(instance_ids, command)       ← pluggable
        │     └─ SSMExecutor (v1): ssm.send_command → poll get_command_invocation
        │        [alt later: PerHostLLMExecutor | RedpandaDaemonExecutor — same interface]
        └─ aggregate → PII-scrub → truncate → return per-host results
```

**Reasoning stays central** (one agent). Hosts only ever *execute a fixed read-only command and return output* — the "thin worker" model.

## Components & files

New, isolated module (matches the "separate file, don't touch existing" preference):
- **`backend/app/fleet.py`** (NEW) — holds:
  - `CATALOG: dict[str, callable]` — the read-only diagnostic allowlist, each entry a fixed command builder. Examples: `disk`→`df -hPT`; `memory`→`free -m`; `top_procs`→`ps -eo pid,pcpu,pmem,rss,comm --sort=-pcpu | head -n 15`; `listening_ports`→`ss -ltnp`; `load`→`uptime; cat /proc/loadavg`; `service_status`→`systemctl status --no-pager {svc} | head -n 40`; `recent_errors`→`journalctl -u {svc} -p err -n 50 --no-pager`; `journal_tail`→`journalctl -u {svc} -n 80 --no-pager`. **No mutating verbs anywhere.**
  - `resolve_targets(target) -> list[dict]` — reuse `graph.load()`, iterate `nodes` where `kind=="instance"`, read `selectors["instance_id"]` / `selectors["private_ip"]` / `selectors["state"]`, group by `community_name`. Supports target forms: `instance_ids=[...]`, `platform="<community_name>"`, `name_contains="..."`, `scope="all"`. Default filter `state=="running"`. Applies `max_hosts` cap and logs truncation.
  - `class FleetExecutor` (interface) + `class SSMExecutor` (v1 impl) using `aws_signals._client("ssm")`: `send_command(InstanceIds=..., DocumentName="AWS-RunShellScript", Parameters={"commands":[cmd]}, TimeoutSeconds=...)`, then poll `get_command_invocation` per instance until terminal, collect stdout.
  - `scrub_pii(text)` + per-host output truncation (~4 KB).
- **`backend/app/agent.py`** (EDIT) — add one `{"name":"run_fleet_diagnostic","description":...,"input_schema":...}` dict to `TOOLS`, and an `if name == "run_fleet_diagnostic":` branch in `_run_tool()` that calls `fleet.py`, wrapped in the existing `_safe(...)` helper. (Auto-flows to both the SDK path via `_make_tool` and the legacy path via `_agent_tools()`.)
- **`backend/app/sdk_agent.py`** (EDIT) — add `run_fleet_diagnostic` to the `mcp__sre__<...>` tool listing in the `SDK_SYSTEM` docstring so the model knows it exists. (`_ALLOWED` already permits `mcp__sre__*` — no change.)

Reused as-is: `graph.load()` (mtime-cached host registry), `aws_signals._client("ssm")` (cached, region-configured boto3), `agent._safe()` (AccessDenied → graceful).

Tool input schema (the model picks `check` from an enum; it never supplies raw shell):
- `check`: enum of `CATALOG` keys.
- `target`: one of `instance_ids | platform | name_contains | scope`.
- `service`: optional, only for service/journal checks, **validated `^[A-Za-z0-9._@-]{1,64}$`**.
- `max_hosts`: default 25, hard cap 50.

Optional (Phase 2): `GET/POST /fleet` endpoint in `main.py` + a "Fleet check" action in the dashboard UI. Not required for the agent to use the tool.

## Security posture (load-bearing — agent runs `permission_mode="bypassPermissions"`)

The tool executes with no human approval step, so safety must be **by construction**:
1. **Enum-only commands.** The model chooses a `check`; the actual shell string comes from `CATALOG` server-side. No arbitrary shell is ever accepted. This is the single most important control.
2. **Read-only catalog.** Every command is observation-only. Note SSM `AWS-RunShellScript` runs **as root** — so the catalog being immutable and read-only-only is non-negotiable; no code path builds a mutating command.
3. **Input validation.** The only free-text param (`service`) is regex- and length-limited to block injection.
4. **Caps & logging.** `max_hosts` fan-out cap and per-host output truncation; any truncation/host-drop is `log()`-ed (no silent scope loss).
5. **PII scrub.** All returned output passes `scrub_pii()` (emails, GSTIN/PAN-shaped tokens, phone numbers) before entering model context — enforces the org "no customer PII" rule even though these are ops diagnostics.
6. **Least-privilege IAM.** Prefer a **dedicated scoped policy/role** over widening the existing read path. v1 pragmatic: add scoped SSM actions to `mcp_aws_readonly`; hardening (Phase 3): a **custom read-only SSM document** so `ssm:SendCommand` can be resource-restricted to just that document + region + instances-by-tag.
7. **Audit.** Every `SendCommand` lands in CloudTrail; the tool also logs (invoker, check, resolved targets) locally.

## Prerequisites (external — needs senior/IT; the "secondary" items, required before Phase 1 works)

1. **IAM** on the principal the box uses (`mcp_aws_readonly`, acct `937341224138`, `ap-south-1`): add `ssm:DescribeInstanceInformation`, `ssm:SendCommand`, `ssm:GetCommandInvocation`, `ssm:ListCommandInvocations`. Note: `SendCommand` is a write-ish action (even for read-only commands) → explicit senior sign-off; scope it as tightly as possible.
2. **SSM coverage check** (once IAM #1 lands): run `ssm.describe_instance_information()` → confirm `N / 119` instances are managed. Managed requires the SSM agent (confirmed present on the box) **+** an instance profile with `AmazonSSMManagedInstanceCore` **+** network path to SSM endpoints. Instances missing the role won't be reachable.
3. Region stays `ap-south-1`.

## Phased rollout

- **Phase 0 — Enablement (senior/IT):** IAM policy (#1) + coverage verification (#2). No app code depends on the architecture fork.
- **Phase 1 — Core tool, pilot hosts:** build `fleet.py` (catalog + resolver + `SSMExecutor` + scrub) and the `run_fleet_diagnostic` tool, **restricted to an allowlist of 2–3 `instance_ids`** (the box + one or two) to validate end-to-end safely. Read-only.
- **Phase 2 — Fleet targeting + agent integration:** enable `platform` / `name_contains` / `scope=all` targeting with caps; add the tool to `SDK_SYSTEM`; exercise it in an RCA flow ("check disk on the Data platform"). Optional `/fleet` endpoint + UI action.
- **Phase 3 — Hardening + lock the fork:** custom read-only SSM document + resource-scoped `SendCommand` + dedicated role; result history; optional scheduled fleet-health snapshot. **Revisit the architecture decision with the team** — if they choose per-host LLM or the Redpanda daemon, implement it as an alternate `FleetExecutor` behind the same interface; the tool, catalog, resolver, aggregation, and safety layer are unchanged.

## Verification (end-to-end)

1. **Resolver (local, no AWS):** unit-check `resolve_targets()` against the committed `graph.json` — `platform="ARAP platform"` returns the expected `instance_id` set; `state=="running"` filter applied; `max_hosts` truncates + logs.
2. **Safety:** an out-of-enum `check` is rejected; a `service` value with shell metacharacters (`;`, `|`, backticks) is rejected by the regex; confirm no catalog entry contains a mutating verb.
3. **Coverage (needs IAM):** `ssm.describe_instance_information()` returns the managed set.
4. **Tool pilot:** `run_fleet_diagnostic(check="disk", target={"instance_ids":["<box>"]})` returns the box's `df` output; `check="service_status", service="sre-backend"` returns unit status.
5. **Through the copilot:** ask a question that triggers it (e.g. "why is the Data platform slow — check disk and recent errors") → agent calls `run_fleet_diagnostic` → per-host output returned → agent reasons over it. Confirm CloudTrail logged the `SendCommand` as read-only.
6. **PII:** feed a synthetic log line containing an email/GSTIN through `scrub_pii()` and confirm it's redacted before return.

## Open decision to carry into the team discussion

Executor mechanism (SSM vs per-host LLM vs Redpanda daemon). Plan builds **SSM v1** now behind a `FleetExecutor` interface; the other two remain drop-in alternatives. Nothing else in the design changes with that choice.
