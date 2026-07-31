#!/usr/bin/env bash
# Pull latest, rebuild, restart services. Called by CI/CD or manually.
set -euo pipefail
cd "$(dirname "$0")/.."
git pull --ff-only
bash deploy/setup.sh
sudo systemctl restart sre-backend sre-frontend
echo "==> deployed; backend:"; curl -s -o /dev/null -w '  /reveal-data -> %{http_code}\n' localhost:3000/reveal-data || true
