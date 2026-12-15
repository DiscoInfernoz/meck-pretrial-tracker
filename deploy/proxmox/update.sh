#!/usr/bin/env bash
# Pull the latest code and rebuild. Installed as /usr/local/bin/meck-update.
set -euo pipefail
APP_DIR="${APP_DIR:-/opt/meck}"
cd "$APP_DIR"
git pull --ff-only
# Keep the helper scripts in step with the code.
install -m 755 deploy/proxmox/backup.sh /usr/local/bin/meck-backup
install -m 755 deploy/proxmox/update.sh /usr/local/bin/meck-update
docker compose -f docker-compose.archive.yml up -d --build
if docker ps -a --format '{{.Names}}' | grep -qx meck-pretrial-tracker; then
  docker compose -f docker-compose.yml up -d --build
fi
docker image prune -f >/dev/null
docker compose -f docker-compose.archive.yml ps
