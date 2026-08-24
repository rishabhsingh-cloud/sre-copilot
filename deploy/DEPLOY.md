# SRE Copilot — EC2 deployment runbook

Target: private EC2 box `ip-10-200-10-109`, run as user **`rishabh`** (same user `claude`
is logged in as, so the Agent SDK inherits the subscription login → Opus 4.8).

> **⚠️ Shared box — coexists with an existing project.** This box already runs
> **`rca-claude-agent`** (uvicorn on **:8000**, fronted by nginx `agents.mastersindia.co`,
> plus Phoenix on **:6006**). Do **NOT** touch its port 8000, its `agents.mastersindia.co`
> nginx site, its Phoenix, or its venv. SRE Copilot uses its **own** ports to stay clear:
>
> | Piece | rca-claude-agent (leave alone) | **SRE Copilot** |
> |---|---|---|
> | Backend (uvicorn) | :8000 | **:8100** |
> | Frontend (Next.js) | — | **:3100** |
> | nginx | `agents.mastersindia.co` :80 | **new block on :9037** |
> | Phoenix | :6006 | — |

Serving: **nginx single-origin** on a dedicated port → `next start` (:3100), which
proxies the API to uvicorn (:8100) via Next rewrites. Reached at
`http://<box-ip>:9037`. Access: VPN/security-group only.

Paths below assume the repo lives at `/home/rishabh/sre-copilot`. Footprint ≈ 1.1 GB
installed + build caches; box had ~4.4 GB free — fits, but the deploy script purges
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
ExecStart=/home/rishabh/sre-copilot/backend/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8100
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
Environment=PORT=3100
# Point Next's API rewrites at OUR backend (:8100), not the default :8000 (that's rca-claude-agent!)
Environment=BACKEND_INTERNAL_URL=http://127.0.0.1:8100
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
curl -s localhost:8100/ ; curl -s -o /dev/null -w '%{http_code}\n' localhost:3100/reveal-data
```

> **PATH is the #1 gotcha:** adjust the `Environment=PATH=` lines to wherever `node`
> and the `claude` binary actually live on the box (`which node`, `which claude`).
> If the backend can't reach the subscription login it 401s — fix HOME/PATH/user.

---

## 4. nginx (single origin, private — dedicated port, coexists with agents.mastersindia.co)

This box's nginx already serves `agents.mastersindia.co` and `default` on :80. We add a
**brand-new server block on port :9037** and touch nothing else. Put it in its own file
so it's easy to reason about and remove:

`/etc/nginx/sites-available/sre-copilot` (then symlink into `sites-enabled/`):
```nginx
server {
    listen 9037;                    # dedicated port — NOT :80, leaves agents.mastersindia.co alone
    server_name _;

    # Auth gate — the ONLY thing standing between a VPC/VPN user and the agent.
    # Keep this ON. Create the password file with: sudo htpasswd -c /etc/nginx/.htpasswd sre
    # (drop -c to add more users). auth applies to all locations below.
    auth_basic "SRE Copilot";
    auth_basic_user_file /etc/nginx/.htpasswd;

    access_log /var/log/nginx/sre-copilot.access.log;
    error_log  /var/log/nginx/sre-copilot.error.log;

    # API paths go STRAIGHT to the backend (:8100). Do NOT route these through Next —
    # Next's rewrite/undici proxy times out long Opus calls at ~30s (backend needs 50-90s).
    # nginx's 600s timeout governs instead (/report runs take 5-9 min).
    # proxy_buffering off is REQUIRED for /chat/stream (SSE live progress) — with
    # buffering on, nginx holds the event stream until the run ends and the UI sees
    # nothing until the answer. The backend also sends X-Accel-Buffering: no.
    location ~ ^/(reveal-data|ask|chat|report|reports|topology|firing|graph|architecture|packing|health)(/|$) {
        proxy_pass http://127.0.0.1:8100;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_buffering off;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
        proxy_connect_timeout 10s;
    }

    # everything else (the UI) -> Next (:3100)
    location / {
        proxy_pass http://127.0.0.1:3100;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 180s;
    }
}
```
```bash
sudo apt-get install -y apache2-utils                       # provides htpasswd
sudo htpasswd -c /etc/nginx/.htpasswd sre                   # set the shared team password (prompts)
sudo ln -s /etc/nginx/sites-available/sre-copilot /etc/nginx/sites-enabled/sre-copilot
sudo nginx -t && sudo systemctl reload nginx                # reload (not restart) — won't drop agents.mastersindia.co
```

### Access model (how the team reaches it)

Two layers, both required:

1. **Network** — one inbound SG rule on `Gst-AI-Agent-SG` (`sg-07d1e1a17c88664f2`, ap-south-1):
   **`TCP 9037 ← 10.200.8.0/22`** (the VPC CIDR). Nothing public. This is an infra change and
   needs someone with AWS write access — the box's own IAM is read-only by design.
   ```bash
   aws ec2 authorize-security-group-ingress --group-id sg-07d1e1a17c88664f2 --region ap-south-1 \
     --ip-permissions 'IpProtocol=tcp,FromPort=9037,ToPort=9037,IpRanges=[{CidrIp=10.200.8.0/22,Description="SRE dashboard - VPC/VPN internal"}]'
   ```
   Why the VPC CIDR and not the VPN client pool: the corporate VPN hands clients off *inside*
   the VPC, so by the time traffic reaches the box it presents as a `10.200.8.x` address
   (verified from the nginx access log — a VPN client showed up as `10.200.8.132`), not its
   `ppp0` pool address (`10.10.x`, which isn't in any route table). Allowing the VPC CIDR
   covers VPN users + internal hosts, all internal, all behind the password gate above.
2. **Auth** — the nginx `auth_basic` gate (the `sre` login). Live regardless of who reaches `:9037`.

**Reach the UI** at `http://10.200.10.109:9037`, log in as `sre`. Verify from a VPN-connected
laptop (not through the bastion/tunnel): `curl -s -o /dev/null -w '%{http_code}\n' http://10.200.10.109:9037/`
→ `401` = port open + gate live; `200` with `-u sre` = end-to-end good; a timeout = SG rule not applied yet.

All teammates share the one box Claude subscription login — shared rate limits, no per-user
attribution. Fine for a small SRE team. Add TLS (self-signed on `:9037`, or a real cert if you
front it with internal DNS) if you want the password encrypted in transit rather than base64.

---

## 5. Update / redeploy (`deploy/deploy.sh`)

`deploy/deploy.sh` (committed) runs `deploy/setup.sh` (rebuild) then restarts the two
services **if their units are installed** (so the first CI run just builds cleanly).
It does **not** `git pull` — the CI workflow rsyncs the code into `/home/rishabh/sre-copilot`
first, so no repo credentials ever live on the box. Manual redeploy: just re-run the
workflow (`workflow_dispatch`) or push to `main`.

---

## 6. CI/CD — self-hosted runner (⚠️ its OWN directory)

The box is private/VPN-only, so a GitHub-hosted runner can't reach it → use a
**self-hosted runner**. **CRITICAL:** this box ALSO runs `rca-claude-agent`'s runner in
`~/actions-runner` — **do NOT reuse that folder.** SRE copilot's runner lives in a
separate dir **`~/actions-runner-sre`** with its own service
(`actions.runner.rishabhsingh-cloud-sre-copilot.sre-box-runner`). Set up (as `rishabh`):

```bash
mkdir -p ~/actions-runner-sre && cd ~/actions-runner-sre
curl -o actions-runner.tar.gz -L https://github.com/actions/runner/releases/download/v2.336.0/actions-runner-linux-x64-2.336.0.tar.gz
tar xzf actions-runner.tar.gz
./config.sh --url https://github.com/rishabhsingh-cloud/sre-copilot --token <REG_TOKEN> --name sre-box-runner --labels sre-box --unattended
sudo ./svc.sh install rishabh && sudo ./svc.sh start
```

The committed `.github/workflows/deploy.yml` runs on `runs-on: [self-hosted, sre-box]`,
does `actions/checkout` (ephemeral job token — no PAT), rsyncs the tree into
`/home/rishabh/sre-copilot` (excluding `.env`, `.venv`, `node_modules`, `.next`), then
runs `deploy/deploy.sh`. Keep `~/actions-runner-sre/_work` pruned (disk).

**Passwordless sudo for the two restarts** (so CI can restart without a TTY). `rishabh`'s
sudo needs a password, so add a narrow drop-in — one-time, `sudo visudo -f /etc/sudoers.d/sre-deploy`:
```
rishabh ALL=(root) NOPASSWD: /usr/bin/systemctl restart sre-backend sre-frontend, /usr/bin/systemctl restart sre-backend, /usr/bin/systemctl restart sre-frontend
```
This grants *only* those exact restart commands — nothing else. (`which systemctl` to
confirm the path is `/usr/bin/systemctl`.)

---

## 7. Keep the map data fresh (cron on the box)

The sync scripts write snapshots into `backend/app/data`, which is **excluded from the deploy
rsync** — the box owns this data and deploys never clobber it. `deploy/refresh.sh` re-runs the
scripts on a schedule; the backend **auto-reloads changed data files (mtime)**, so no restart
is needed. Live health (alarms / target health) is already fresh per request.

Seed once after the first deploy, then install cron (as `rishabh`, no sudo):
```bash
bash /home/rishabh/sre-copilot/deploy/refresh.sh seed      # initial full populate (writes aws_inventory.json, graph.json, flows.json, l7.json, topology.json)
crontab -e   # add:
*/10 * * * *  /home/rishabh/sre-copilot/deploy/refresh.sh fast  >> /home/rishabh/.sre-copilot/refresh.log 2>&1
5,35 * * * *  /home/rishabh/sre-copilot/deploy/refresh.sh infra >> /home/rishabh/.sre-copilot/refresh.log 2>&1
17 2 * * *    /home/rishabh/sre-copilot/deploy/refresh.sh daily >> /home/rishabh/.sre-copilot/refresh.log 2>&1
```
Cadence: **flows + L7 every 10 min**, **AWS discovery → graph rebuild every 30 min** (offset
:05/:35 so it doesn't overlap the fast tier), **topology nightly**. Log at `~/.sre-copilot/refresh.log`.
Net: new instances/routes appear within ~30 min, traffic within ~10 min, and the map's 30s poll
surfaces it live.

## Notes / TODO before first deploy
- **Pin `backend/requirements.txt`** to exact versions (currently floors). Run
  `backend/.venv/bin/pip freeze > backend/requirements.txt` from the working Mac venv
  so the box installs the same set (incl. mcp, awslabs.cloudwatch-mcp-server, claude-agent-sdk).
- Confirm `node`/`claude` paths for the systemd `PATH=` lines.
- Data files `backend/app/data/graph.json` + `flows.json` ship in the repo (per decision).
- Keep the subscription login fresh (token can expire) — that's the fragility tradeoff
  vs. a billed API key.
```
