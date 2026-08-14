# Plan: FinOps insight via AWS Labs billing + pricing MCP servers

## Context

The copilot today sees *operational* AWS signals (CloudWatch metrics/logs/alarms, health, topology) but has **no cost visibility** — it can't answer "what do we spend, where's the waste, what should we commit to." For a mostly-self-managed fleet (119 EC2, 68 Elastic IPs, 29 LBs, self-hosted DBs, `ap-south-1`) that's where the real savings hide (Savings Plans, rightsizing, idle EIPs/EBS/LBs).

Rather than build custom Cost Explorer sync scripts, we add two **off-the-shelf AWS Labs MCP servers** that the agent mounts exactly like it already mounts CloudWatch:

- **`awslabs.billing-cost-management-mcp-server`** — ~80 read-only tools: Cost Explorer (cost & usage, forecasts, anomalies, **Savings Plans / RI recommendations**), **Compute Optimizer** (EC2/EBS/ASG rightsizing + idle), Cost Optimization Hub, Budgets, Free Tier, Invoicing, Credits. The FinOps core.
- **`awslabs.aws-pricing-mcp-server`** — list-price lookups + cost **modeling** of planned changes (e.g. "estimate moving the Data platform to Graviton"), multi-region compare.

Both are **native stdio** (no `mcp-remote` bridge needed, unlike AWS Knowledge), **read-only**, and use the caller's AWS credentials — identical to the existing CloudWatch MCP integration.

## Architecture — mirror the existing CloudWatch MCP pattern

Reference the working pattern in `backend/app/sdk_agent.py`:
- `_CW_CMD` (L42) = `<backend>/.venv/bin/awslabs.cloudwatch-mcp-server` — a **pip-installed console script in the venv**.
- `_cw_env` (L68–76) — forwards `FASTMCP_LOG_LEVEL`, region, and the AWS credential env vars (the stdio launcher does **not** inherit the parent env).
- `_MCP_SERVERS` (L77–92) — dict of `{name: {"command","args","env"}}`, each gated behind an `ENABLE_*` env flag + an `os.path.exists` check.
- `_ALLOWED` (L103) — `["mcp__sre__*", "mcp__cloudwatch__*", "mcp__aws_knowledge__*"]`.
- `SDK_SYSTEM` (L95–101) — docstring that lists each server's tool namespace so the model knows they exist.

The two new servers slot in identically (keyed `"billing"` and `"pricing"` → `mcp__billing__*`, `mcp__pricing__*`).

## Components & files

- **`backend/requirements.txt`** (EDIT) — add `awslabs.billing-cost-management-mcp-server` and `awslabs.aws-pricing-mcp-server`; `pip install` into `backend/.venv` (avoids needing `uv`/`uvx` on the box, matches the CloudWatch install). Yields `.venv/bin/awslabs.billing-cost-management-mcp-server` and `.venv/bin/awslabs.aws-pricing-mcp-server`.
- **`backend/app/sdk_agent.py`** (EDIT):
  - Add binary path constants (like `_CW_CMD`): `_BILLING_CMD`, `_PRICING_CMD` under `.venv/bin/`.
  - Add a `_cost_env` builder (reuse/clone `_cw_env`): forwards the AWS creds + `FASTMCP_LOG_LEVEL`. **Region note below** — set per-server.
  - Extend `_MCP_SERVERS`, each gated:
    ```python
    if os.getenv("ENABLE_PRICING_MCP", "1") != "0" and os.path.exists(_PRICING_CMD):
        _MCP_SERVERS["pricing"] = {"command": _PRICING_CMD, "args": [], "env": _cost_env(region="ap-south-1")}
    if os.getenv("ENABLE_BILLING_MCP", "0") != "0" and os.path.exists(_BILLING_CMD):
        _MCP_SERVERS["billing"] = {"command": _BILLING_CMD, "args": [], "env": _cost_env(region="ap-south-1")}
    ```
    (Billing defaults **off** until the IAM + account prerequisites clear; pricing defaults on — it has no prerequisites.)
  - Add `"mcp__pricing__*"`, `"mcp__billing__*"` to `_ALLOWED`.
  - Add the two namespaces (with a one-line description of each) to `SDK_SYSTEM` so the agent uses them for cost questions.
- **`backend/.env`** (box, not committed) — `ENABLE_PRICING_MCP=1`, `ENABLE_BILLING_MCP=1` (once ready). Same AWS creds already present (`mcp_aws_readonly`).
- **Optional (later): dashboard "Cost" view** — a toggle beside Network/L7/AWS, plus a `sync/discover_costs.py` that joins Cost Explorer output to the existing **platform grouping** (`community_name` from `build_graph_from_aws.platform()`) for cost-per-platform. Not required for the agent to answer cost questions conversationally.

## Prerequisites — Phase 0 (checks + IAM before billing works at all)

These decide whether the **billing** MCP returns anything. The **pricing** MCP needs none of them.

1. **⚠️ Payer vs member account** — Cost Explorer data usually lives only in the AWS Organization's **management (payer) account**. If `937341224138` is a *member* account, `ce:*` calls may be blocked or show only this account's slice. **Confirm account type first** (with whoever owns the Org) — else the billing MCP connects but returns nothing useful.
2. **Compute Optimizer enrollment** — opt-in (free). If not enrolled, the rightsizing/idle tools return empty. Check via the MCP's `get_enrollment_status` (or `aws compute-optimizer get-enrollment-status`).
3. **IAM** — add a read-only FinOps policy to `mcp_aws_readonly` (senior sign-off; all read-only):
   ```json
   {
     "Version": "2012-10-17",
     "Statement": [{
       "Sid": "FinOpsReadOnly",
       "Effect": "Allow",
       "Action": [
         "ce:Get*", "ce:List*", "ce:Describe*",
         "compute-optimizer:Get*", "compute-optimizer:Describe*",
         "cost-optimization-hub:Get*", "cost-optimization-hub:List*",
         "budgets:ViewBudget", "budgets:Describe*",
         "pricing:Get*", "pricing:List*", "pricing:Describe*",
         "freetier:GetFreeTierUsage", "ec2:DescribeVolumes"
       ],
       "Resource": "*"
     }]
   }
   ```
   (Skip `athena:*`/`s3:*`/`billingconductor:*`/`invoicing:*` unless you actually use Storage Lens or consolidated billing.)
4. **Region interplay (verify)** — Cost Explorer is a **global service pinned to `us-east-1`** (boto3 uses that endpoint regardless), while **Compute Optimizer is regional** (your fleet is `ap-south-1`). Set `AWS_REGION=ap-south-1` so Compute Optimizer sees your instances, and **verify CE still returns data** in Phase 2 (it should, since the SDK pins CE to us-east-1 internally). If CE errors on region, that's the knob to revisit.

## Security & cost posture

- **Read-only** — both servers only query; no infra or billing changes. Consistent with the strict read-only stance.
- **Scoped IAM** — the policy above is read-only and cost-scoped; does not widen the operational read path beyond cost APIs.
- **CE API costs $0.01 per request** — trivial per call, but an agent looping over Cost Explorer adds up. Soft mitigation: prefer the coarser tools, and (later) a call-count guard.
- **Large tool surface** — the billing MCP exposes ~80 tools. Start with `mcp__billing__*` allowed; if tool-selection noise is a problem, narrow `_ALLOWED` to the specific tools we use (Cost Explorer + Compute Optimizer + Cost Optimization Hub + Budgets).
- **Data sensitivity** — cost/account data is company financial metadata, not customer PII; fine in the private repo, but keep it off any public surface (the dashboard is VPC-only + password-gated already).

## Phased rollout (de-risked order)

- **Phase 0 — Checks:** confirm payer-vs-member (#1), Compute Optimizer enrollment (#2), get the IAM policy applied (#3). Senior/Org-owner.
- **Phase 1 — Pricing MCP first (no prerequisites):** pip-install both; wire + enable **pricing** only. Validates the whole stdio/venv/allowed-tools/SDK_SYSTEM plumbing against a server that can't be blocked by account/enrollment issues. Confirm the agent can answer a pricing question.
- **Phase 2 — Billing MCP:** once #1–#3 clear, flip `ENABLE_BILLING_MCP=1`. Verify Cost Explorer + Compute Optimizer return real data; confirm the region interplay (#4).
- **Phase 3 — Surface + guardrails:** optional dashboard "Cost" view (cost-per-platform via the existing grouping), Budgets + Cost Anomaly Detection surfaced next to incidents, and a CE call-count soft cap. Narrow `_ALLOWED` if needed.

## Verification (end-to-end)

1. **Install/connect:** `.venv/bin/awslabs.aws-pricing-mcp-server` and `…billing-cost-management-mcp-server` exist; on backend start, logs show both MCP servers connected (not "pending"). Restart: `sudo systemctl restart sre-backend`.
2. **Pricing (Phase 1):** ask the copilot "what's the hourly price of an m6i.large in ap-south-1?" → `mcp__pricing__*` returns a figure.
3. **Account/enrollment (Phase 0/2):** `get_enrollment_status` returns enrolled; a trivial `ce:GetCostAndUsage` (last 7 days, total) returns non-empty → confirms payer-account visibility.
4. **Billing (Phase 2), through the copilot:**
   - "What's our biggest spend by service last month?" → Cost Explorer.
   - "Which instances are rightsizing candidates?" → Compute Optimizer.
   - "Do we have a Savings Plan recommendation?" → `get_savings_plans_purchase_recommendation`.
   - "Any cost anomalies this month?" → `get_anomalies`.
5. **Read-only proof:** confirm (CloudTrail) only `Get*/List*/Describe*` cost calls were made — no mutations.
6. **Toggle safety:** set `ENABLE_BILLING_MCP=0`, restart → agent still runs, just reports cost tooling unavailable (graceful-degrade, like the existing MCPs).

## Open items to carry forward

- Payer-vs-member account answer (#1) — gates everything billing.
- Whether to also build the dashboard **cost-per-platform** view (Phase 3) or keep FinOps purely conversational via the agent.
- Optional: a scheduled monthly "cost + waste snapshot" (unattached EIPs/EBS, idle LBs, gp2→gp3, top movers) written to `app/data`, surfaced in the UI.
