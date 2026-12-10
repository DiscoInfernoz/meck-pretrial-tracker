#!/usr/bin/env bash
# Pull the latest code and rebuild. Installed as /usr/local/bin/meck-update.
set -euo pipefail
APP_DIR="${APP_DIR:-/opt/meck}"
cd "$APP_DIR"
git pull --ff-only
docker compose -f docker-compose.archive.yml up -d --build
if docker ps -a --format '{{.Names}}' | grep -qx meck-pretrial-tracker; then
  docker compose -f docker-compose.yml up -d --build
fi
docker image prune -f >/dev/null
docker compose -f docker-compose.archive.yml ps
