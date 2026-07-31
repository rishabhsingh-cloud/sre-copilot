# SRE Copilot

A natural-language SRE assistant for the Masters India AWS estate (ap-south-1).

Ask questions like *"is anything down right now?"* or *"why is CommonAPI slow?"* and get:
- a plain-English answer grounded in **live** CloudWatch alarms, ALB target health and EC2 status,
- the **affected service path** highlighted on a topology graph (colored by health),
- the **diagnostic steps** the agent ran and the **actions it recommends**.

Read-only by design: the agent only *describes* and *recommends* — it never mutates infrastructure.

## Architecture

```
Next.js UI  ──ask()──▶  FastAPI  ──▶  Claude (tool-use loop)
  │  topology graph                      │
  │  chat + steps                        ├─ get_topology()        → stored topology.json (stable)
  └──◀── diagnosis ─────────────────────┤─ get_service_health()   → LIVE CloudWatch / ELB / EC2 (boto3, read-only)
                                          └─ list_firing_alarms()  → LIVE
```

- **Topology** (`backend/app/data/topology.json`) is the *stable* dependency graph — services, tiers, edges, and the selectors (IPs / target-group names) that map a service to its live signals. Refreshed on a schedule by `backend/sync/sync_topology.py`, **not** per question.
- **Health** is fetched live per question via read-only AWS APIs.

## Prerequisites
- Python 3.11+, Node 18+
- AWS credentials with read-only access (the `mcp_aws_readonly` profile works). See `../INFRASTRUCTURE_TOPOLOGY.md` §11 for permissions to add for full coverage.
- An Anthropic API key.

## Run

Backend:
```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # fill in ANTHROPIC_API_KEY; AWS_REGION defaults to ap-south-1
uvicorn app.main:app --reload --port 8000
```

Frontend:
```bash
cd frontend
npm install
npm run dev               # http://localhost:3000
```

Open http://localhost:3000, ask a question, watch the graph light up.

## Refreshing the topology
```bash
cd backend && python -m sync.sync_topology   # re-derives topology.json from AWS
```
Wire this to cron / EventBridge on whatever cadence suits (daily is plenty — structure rarely changes).
