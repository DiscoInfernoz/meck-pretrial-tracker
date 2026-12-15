#!/usr/bin/env bash
# Run INSIDE THE VM with sudo. Installs Docker, sets the time zone, clones the
# repo and starts the archive. Safe to re-run: finished steps are skipped.
#
# The repository is public, so it's cloned over HTTPS with no key. For a
# private fork, set REPO=git@github.com:<you>/<repo>.git and the script will
# create a read-only deploy key for you to add on GitHub.
#
#   sudo bash 2-setup-vm.sh                 # archive only (default)
#   sudo DEPLOY_TRACKER=1 bash 2-setup-vm.sh   # also the public dashboard on :8080
set -euo pipefail

REPO="${REPO:-https://github.com/DiscoInfernoz/meck-pretrial-tracker.git}"
BRANCH="${BRANCH:-personal-archive}"
APP_DIR="${APP_DIR:-/opt/meck}"
DEPLOY_TRACKER="${DEPLOY_TRACKER:-0}"
KEY=/root/.ssh/meck_deploy

[ "$(id -u)" = 0 ] || { echo "Run with sudo."; exit 1; }
export DEBIAN_FRONTEND=noninteractive

echo "== Packages"
apt-get update -q
apt-get install -y -q ca-certificates curl git sqlite3 qemu-guest-agent unattended-upgrades
systemctl enable --now qemu-guest-agent || true
timedatectl set-timezone America/New_York

echo "== Docker"
if ! command -v docker >/dev/null; then
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  . /etc/os-release
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian $VERSION_CODENAME stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update -q
  apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
systemctl enable --now docker

if [[ "$REPO" == git@* ]]; then
  echo "== GitHub deploy key"
  mkdir -p /root/.ssh && chmod 700 /root/.ssh
  [ -f "$KEY" ] || ssh-keygen -q -t ed25519 -N "" -C "meck-archive-vm" -f "$KEY"
  grep -q meck_deploy /root/.ssh/config 2>/dev/null || cat >> /root/.ssh/config <<CFG
Host github.com
  IdentityFile $KEY
  IdentitiesOnly yes
CFG
  ssh-keyscan -q github.com >> /root/.ssh/known_hosts 2>/dev/null
  github_ok() {
    # ssh -T always exits 1 on GitHub, so check the greeting text instead.
    local out
    out="$(ssh -o BatchMode=yes -o ConnectTimeout=15 -T git@github.com 2>&1 || true)"
    grep -q "successfully authenticated" <<<"$out"
  }
  until github_ok; do
    echo
    echo "Add this READ-ONLY deploy key to the repo:"
    echo "  GitHub > DiscoInfernoz/meck-pretrial-tracker > Settings > Deploy keys > Add deploy key"
    echo "  (leave 'Allow write access' unchecked)"
    echo
    cat "$KEY.pub"
    echo
    read -rp "Press Enter once the key is added..." _
  done
fi

echo "== Code"
if [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" remote set-url origin "$REPO"
  git -C "$APP_DIR" fetch -q origin "$BRANCH" && git -C "$APP_DIR" checkout -q "$BRANCH" && git -C "$APP_DIR" pull -q --ff-only
else
  git clone -q -b "$BRANCH" "$REPO" "$APP_DIR"
fi

echo "== Start"
cd "$APP_DIR"
docker compose -f docker-compose.archive.yml up -d --build
if [ "$DEPLOY_TRACKER" = 1 ]; then
  docker compose -f docker-compose.yml up -d --build
fi

echo "== Nightly database backup (03:15, keeps 7)"
install -m 755 deploy/proxmox/backup.sh /usr/local/bin/meck-backup
echo "15 3 * * * root /usr/local/bin/meck-backup >> /var/log/meck-backup.log 2>&1" > /etc/cron.d/meck-backup
install -m 755 deploy/proxmox/update.sh /usr/local/bin/meck-update

sleep 5
docker compose -f docker-compose.archive.yml ps
echo
echo "Done. The archive is running and backfilling."
echo "  Progress:  sudo docker compose -f $APP_DIR/docker-compose.archive.yml exec archiver python -m archive status"
echo "  Logs:      sudo docker logs -f meck-arrest-archive"
echo "  Update:    sudo meck-update"
echo "  Browse:    http://$(hostname -I | awk '{print $1}'):8001  (home network only)"
echo "  Exports:   $APP_DIR/archive-data/exports/ (de-identified CSVs, rewritten nightly)"
echo "  Next:      on the Proxmox host, run 3-backup-job.sh for off-VM backups"
[ "$DEPLOY_TRACKER" = 1 ] && echo "  Dashboard: http://$(hostname -I | awk '{print $1}'):8080"
exit 0
