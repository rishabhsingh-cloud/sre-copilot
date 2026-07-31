# SRE Copilot — EC2 deployment runbook

Target: private EC2 box `ip-10-200-10-109`, run as user **`rishabh`** (same user `claude`
is logged in as, so the Agent SDK inherits the subscription login → Opus 4.8).
Serving: **nginx single-origin** → `next start` (:3000), which proxies the API to
uvicorn (:8000) via Next rewrites. Access: VPN/security-group only.

Paths below assume the repo lives at `/home/rishabh/sre-copilot`. Footprint ≈ 1.1 GB
installed + build caches; box had 5.3 GB free — fine, but the deploy script purges
caches to be safe.

---

## 0. Prerequisites on the box (one-time)

```bash
# Python 3.10+ (Agent SDK requirement), Node 18+ (Next 14), nginx, git
python3 --version        # must be >= 3.10
node --version           # must be >= 18
# install nginx + git (portable across Ubuntu/apt, AL2/yum, AL2023/dnf):
if command -v apt-get >/dev/null; then sudo apt-get update && sudo apt-get install -y nginx git
elif command -v dnf >/dev/null; then sudo dnf install -y nginx git
elif command -v yum >/dev/null; then sudo yum install -y nginx git; fi

# The Agent SDK auth: rishabh must be logged into Claude Code on this box.
claude auth status       # should show a logged-in subscription
# (durability backup: `claude setup-token` -> put CLAUDE_CODE_OAUTH_TOKEN in the .env below)
```

**IAM:** attach an instance role to this EC2 with the read-only policy in
`iam/sre-agent-readonly-policy.json` (CloudWatch + EC2/ELB describe + S3 flow-log reads).
Then no static AWS keys are needed — boto3 and the CloudWatch MCP use the role.

---

## 1. Get the code + secrets

```bash
cd /home/rishabh
git clone <your-private-repo-url> sre-copilot      # or the CI/CD checkout
cd sre-copilot

# Backend env (NOT in git). Copy the template and fill the New Relic key.
cp backend/.env.example backend/.env
# edit backend/.env:
#   NEWRELIC_API_KEY=NRAK-...      (or inject from SSM/Secrets Manager)
#   ANTHROPIC_MODEL=claude-opus-4-8
#   do NOT set ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN (subscription login is used)
```

---

## 2. Build (`deploy/setup.sh` — one-time, and re-run on each deploy)

`deploy/setup.sh`:
```bash
#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

# backend venv
python3 -m venv backend/.venv
backend/.venv/bin/pip install --upgrade pip
backend/.venv/bin/pip install -r backend/requirements.txt
backend/.venv/bin/pip install "mcp>=1.0" "awslabs.cloudwatch-mcp-server" "claude-agent-sdk==0.2.126"
backend/.venv/bin/pip cache purge || true          # reclaim build cache

# frontend build
cd frontend
npm ci
npm run build
npm cache clean --force || true
```

> Pin exact versions in `backend/requirements.txt` before first deploy (see note at bottom).

---

## 3. systemd services (run as `rishabh`, so the Claude login is found)

`/etc/systemd/system/sre-backend.service`:
```ini
[Unit]
Description=SRE Copilot backend (FastAPI/uvicorn, Agent SDK/Opus)
After=network-online.target

[Service]
User=rishabh
WorkingDirectory=/home/rishabh/sre-copilot/backend
EnvironmentFile=/home/rishabh/sre-copilot/backend/.env
# HOME + PATH must let the Agent SDK's CLI find the subscription login and node:
Environment=HOME=/home/rishabh
Environment=PATH=/home/rishabh/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/home/rishabh/sre-copilot/backend/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

`/etc/systemd/system/sre-frontend.service`:
```ini
[Unit]
Description=SRE Copilot frontend (Next.js)
After=network-online.target sre-backend.service

[Service]
User=rishabh
WorkingDirectory=/home/rishabh/sre-copilot/frontend
Environment=HOME=/home/rishabh
Environment=PATH=/home/rishabh/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=PORT=3000
# BACKEND_INTERNAL_URL defaults to http://localhost:8000 (Next rewrites target)
ExecStart=/usr/bin/npm --prefix /home/rishabh/sre-copilot/frontend run start
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now sre-backend sre-frontend
systemctl status sre-backend sre-frontend
curl -s localhost:8000/ ; curl -s -o /dev/null -w '%{http_code}\n' localhost:3000/reveal-data
```

> **PATH is the #1 gotcha:** adjust the `Environment=PATH=` lines to wherever `node`
> and the `claude` binary actually live on the box (`which node`, `which claude`).
> If the backend can't reach the subscription login it 401s — fix HOME/PATH/user.

---

## 4. nginx (single origin, private)

`/etc/nginx/conf.d/sre-copilot.conf`:
```nginx
server {
    listen 80;
    server_name ip-10-200-10-109;   # or your internal DNS name

    # everything goes to Next; Next rewrites the API paths to :8000
    location / {
        proxy_pass http://127.0.0.1:3000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 180s;      # Opus diagnoses can take ~60-90s
    }

    # OPTIONAL private-box auth:
    # auth_basic "SRE Copilot"; auth_basic_user_file /etc/nginx/.htpasswd;
}
```
```bash
sudo nginx -t && sudo systemctl reload nginx
```
Lock inbound to your VPN/office CIDR in the EC2 security group. Add TLS (certbot or an
internal CA) if you want https.

---

## 5. Update / redeploy (`deploy/deploy.sh`)

```bash
#!/usr/bin/env bash
set -euo pipefail
cd /home/rishabh/sre-copilot
git pull --ff-only
bash deploy/setup.sh
sudo systemctl restart sre-backend sre-frontend
```

---

## 6. CI/CD (recommended: self-hosted runner on the box)

Because the box is private/VPN-only, a GitHub-hosted runner can't reach it. Install a
**self-hosted GitHub Actions runner** on the box (as `rishabh`), then:

`.github/workflows/deploy.yml`:
```yaml
name: deploy
on: { push: { branches: [main] } }
jobs:
  deploy:
    runs-on: [self-hosted, sre-box]
    steps:
      - uses: actions/checkout@v4
      - run: bash deploy/deploy.sh
```
The runner already has the repo path; `deploy.sh` rebuilds and restarts. Keep the
runner's `_work` dir pruned (disk). Alternative: skip Actions and trigger `deploy.sh`
via a cron/webhook after pushing to the private repo.

---

## Notes / TODO before first deploy
- **Pin `backend/requirements.txt`** to exact versions (currently floors). Run
  `backend/.venv/bin/pip freeze > backend/requirements.txt` from the working Mac venv
  so the box installs the same set (incl. mcp, awslabs.cloudwatch-mcp-server, claude-agent-sdk).
- Confirm `node`/`claude` paths for the systemd `PATH=` lines.
- Data files `backend/app/data/graph.json` + `flows.json` ship in the repo (per decision).
- Keep the subscription login fresh (token can expire) — that's the fragility tradeoff
  vs. a billed API key.
```
