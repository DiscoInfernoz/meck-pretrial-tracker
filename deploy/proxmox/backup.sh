#!/usr/bin/env bash
# Consistent nightly copy of the archive database (safe while it's running),
# checked, compressed, keeping the last $KEEP. Installed as
# /usr/local/bin/meck-backup and run from /etc/cron.d/meck-backup.
#
# These copies live on the VM's own disk. They protect against mistakes and
# bad data, not a dead disk: also schedule Proxmox VM backups to other storage
# (3-backup-job.sh on the Proxmox host), which also covers the photos.
set -euo pipefail
APP_DIR="${APP_DIR:-/opt/meck}"
DEST="${DEST:-/var/backups/meck}"
KEEP="${KEEP:-7}"
mkdir -p "$DEST"
chmod 700 "$DEST"
for db in "$APP_DIR/archive-data/archive.db" "$APP_DIR/data/tracker.db"; do
  [ -f "$db" ] || continue
  out="$DEST/$(basename "$db" .db)-$(date +%F).db"
  sqlite3 "$db" ".backup '$out'"
  check="$(sqlite3 "$out" 'PRAGMA quick_check;')"
  if [ "$check" != "ok" ]; then
    echo "$(date -Is) BACKUP FAILED CHECK: $out: $check" >&2
    mv "$out" "$out.bad"
    exit 1
  fi
  gzip -f "$out"
  ls -1t "$DEST/$(basename "$db" .db)-"*.db.gz | tail -n +$((KEEP + 1)) | xargs -r rm -f
done
# Secrets that keep anonymous IDs stable; without them a restore changes every ID.
for f in "$APP_DIR/archive-data/export_salt" "$APP_DIR/data/anon_salt"; do
  [ -f "$f" ] && cp -p "$f" "$DEST/$(basename "$(dirname "$f")")-$(basename "$f")"
done
echo "$(date -Is) backup ok: $(ls -1 "$DEST"/*.db.gz 2>/dev/null | wc -l) copies, $(du -sh "$DEST" | cut -f1)"
