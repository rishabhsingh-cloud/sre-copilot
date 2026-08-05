#!/usr/bin/env bash
# Build + (re)start the SRE copilot services.
#
# Code is expected to ALREADY be in $APP (the CI workflow rsyncs it there from the
# self-hosted runner's checkout — see .github/workflows/deploy.yml). There is no
# `git pull` here, so no repo credentials ever need to live on the box.
#
# Restart is skipped until the systemd units are installed (one-time bootstrap in
# deploy/DEPLOY.md), so the very first CI run just builds without erroring.
set -euo pipefail
APP="${APP:-/home/rishabh/sre-copilot}"
cd "$APP"

bash deploy/setup.sh

# Robust check: test for the unit FILE, not `systemctl list-unit-files` — the runner's
# service env may not have systemctl on PATH, which silently sent us to the skip branch
# (CI was rsync'ing new code but never restarting). A file test has no PATH dependency.
if [ -f /etc/systemd/system/sre-backend.service ]; then
  # requires a passwordless sudoers rule for exactly these restarts (see DEPLOY.md §6)
  sudo systemctl restart sre-backend sre-frontend
  echo "==> restarted sre-backend + sre-frontend"
  curl -s -o /dev/null -w '  /reveal-data -> %{http_code}\n' localhost:3100/reveal-data || true
else
  echo "==> sre-backend/sre-frontend units not installed yet — build done, skipping restart."
  echo "    Complete the one-time bootstrap in deploy/DEPLOY.md, then re-run/redeploy."
fi
