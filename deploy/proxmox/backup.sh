#!/usr/bin/env bash
# Consistent nightly copy of the archive database (safe while it's running),
# compressed, keeping the last 7. Photos are files that are only ever added,
# so cover them with Proxmox VM backups instead of copying them here.
set -euo pipefail
APP_DIR="${APP_DIR:-/opt/meck}"
DEST="${DEST:-/var/backups/meck}"
KEEP="${KEEP:-7}"
mkdir -p "$DEST"
for db in "$APP_DIR/archive-data/archive.db" "$APP_DIR/data/tracker.db"; do
  [ -f "$db" ] || continue
  out="$DEST/$(basename "$db" .db)-$(date +%F).db"
  sqlite3 "$db" ".backup '$out'"
  gzip -f "$out"
  ls -1t "$DEST/$(basename "$db" .db)-"*.db.gz | tail -n +$((KEEP + 1)) | xargs -r rm -f
done
[ -f "$APP_DIR/data/anon_salt" ] && cp -p "$APP_DIR/data/anon_salt" "$DEST/anon_salt"
echo "$(date -Is) backup ok"
