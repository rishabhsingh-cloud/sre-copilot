#!/usr/bin/env bash
# Scheduled refresh of the map data — run by cron on the box (see DEPLOY.md §7).
# The backend auto-picks-up changed data files (mtime reload), so no restart is needed.
#
#   refresh.sh fast    ~10 min   VPC flows + L7 (traffic & app signals)
#   refresh.sh infra   ~30 min   AWS discovery -> graph rebuild (fleet & routes)
#   refresh.sh daily   nightly   curated topology enrichment
#   refresh.sh seed    once      run everything (initial box seed)
#
# Data lives in backend/app/data (excluded from the deploy rsync — the box owns it).
set -uo pipefail
cd "$(dirname "$0")/../backend" || exit 1
set -a; [ -f .env ] && . ./.env; set +a          # NEWRELIC_API_KEY, AWS_REGION, keys
export AWS_REGION="${AWS_REGION:-ap-south-1}"
PY="./.venv/bin/python"
run() { echo "[$(date -u '+%Y-%m-%d %H:%M:%S')Z] $*"; PYTHONPATH=. "$PY" -m "$@"; }

case "${1:-fast}" in
  fast)  run sync.ingest_flows 12; run sync.build_l7 ;;
  infra) run sync.discover_aws && run sync.build_graph_from_aws ;;
  daily) run sync.sync_topology ;;
  seed)  run sync.discover_aws && run sync.build_graph_from_aws && run sync.ingest_flows 12 && run sync.build_l7 && run sync.sync_topology ;;
  *) echo "usage: refresh.sh {fast|infra|daily|seed}"; exit 2 ;;
esac
echo "[$(date -u '+%H:%M:%S')Z] refresh '$1' done"
