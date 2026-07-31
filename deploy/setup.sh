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
npm run build
npm cache clean --force || true
echo "==> setup complete"
