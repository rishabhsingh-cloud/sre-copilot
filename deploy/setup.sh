#!/usr/bin/env bash
# Build/refresh the backend venv and the frontend bundle. Idempotent; run on each deploy.
set -euo pipefail
cd "$(dirname "$0")/.."

echo "==> backend venv"
python3 -m venv backend/.venv
backend/.venv/bin/pip install --upgrade pip
backend/.venv/bin/pip install -r backend/requirements.txt
backend/.venv/bin/pip cache purge || true

echo "==> frontend build"
cd frontend
npm ci
# Next.js bakes rewrites() destinations into the build (routes-manifest.json) at build
# time — NOT runtime — so BACKEND_INTERNAL_URL must be set HERE, or the rewrite freezes
# to the dev default (localhost:8000, which on this box is the OTHER app). Override by
# exporting BACKEND_INTERNAL_URL before running.
export BACKEND_INTERNAL_URL="${BACKEND_INTERNAL_URL:-http://127.0.0.1:8100}"
npm run build
npm cache clean --force || true
echo "==> setup complete"
