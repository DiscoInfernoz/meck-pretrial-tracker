#!/usr/bin/env bash
# Run on the PROXMOX HOST as root. Schedules a nightly snapshot backup of the
# archive VM (database, photos and all) to a Proxmox storage, ideally a
# different disk, a NAS, or Proxmox Backup Server.
#
#   VMID=105 BACKUP_STORAGE=pbs bash 3-backup-job.sh
#
# List storages that accept backups with:  pvesm status --content backup
set -euo pipefail

VMID="${VMID:?Set VMID to the archive VM id (qm list shows it)}"
BACKUP_STORAGE="${BACKUP_STORAGE:?Set BACKUP_STORAGE (see: pvesm status --content backup)}"
SCHEDULE="${SCHEDULE:-04:30}"     # after the 23:30 pull and the 03:15 database copy
PRUNE="${PRUNE:-keep-daily=7,keep-weekly=4,keep-monthly=6}"

[ "$(id -u)" = 0 ] || { echo "Run as root on the Proxmox host."; exit 1; }
command -v pvesh >/dev/null || { echo "pvesh not found: run this on the Proxmox host."; exit 1; }
qm status "$VMID" >/dev/null || { echo "No VM $VMID here."; exit 1; }
pvesm status --content backup | awk 'NR>1 {print $1}' | grep -qx "$BACKUP_STORAGE" \
  || { echo "Storage '$BACKUP_STORAGE' doesn't accept backups. Choices:"; \
       pvesm status --content backup; exit 1; }

if pvesh get /cluster/backup --output-format json | grep -q "\"vmid\":\"$VMID\""; then
  echo "A backup job for VM $VMID already exists (Datacenter > Backup). Nothing changed."
  exit 0
fi

pvesh create /cluster/backup \
  --schedule "$SCHEDULE" --vmid "$VMID" --storage "$BACKUP_STORAGE" \
  --mode snapshot --compress zstd --prune-backups "$PRUNE" --enabled 1 \
  --comment "meck archive nightly"

echo "Nightly backup of VM $VMID to '$BACKUP_STORAGE' at $SCHEDULE ($PRUNE)."
echo "Check it under Datacenter > Backup. To test now:"
echo "  vzdump $VMID --storage $BACKUP_STORAGE --mode snapshot --compress zstd"
