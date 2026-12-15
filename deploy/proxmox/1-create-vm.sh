#!/usr/bin/env bash
# Run on the PROXMOX HOST as root. Creates a Debian 13 VM sized for the
# arrest archive and its Datasette browser: 2 vCPU, 4 GB RAM, 40 GB disk.
#
#   SSH_KEY=~/.ssh/authorized_keys ./1-create-vm.sh
#
# Override any setting below with an environment variable, e.g.
#   VMID=210 STORAGE=local-zfs IPCONFIG="ip=192.168.1.50/24,gw=192.168.1.1" ./1-create-vm.sh
set -euo pipefail

VMID="${VMID:-$(pvesh get /cluster/nextid)}"
NAME="${NAME:-meck-archive}"
CORES="${CORES:-2}"
MEMORY_MB="${MEMORY_MB:-4096}"
DISK_GB="${DISK_GB:-40}"
STORAGE="${STORAGE:-local-lvm}"          # where the VM disk goes
BRIDGE="${BRIDGE:-vmbr0}"
IPCONFIG="${IPCONFIG:-ip=dhcp}"           # or ip=192.168.1.50/24,gw=192.168.1.1
CI_USER="${CI_USER:-meck}"
SSH_KEY="${SSH_KEY:-/root/.ssh/authorized_keys}"   # public key(s) allowed to log in
IMAGE_URL="${IMAGE_URL:-https://cloud.debian.org/images/cloud/trixie/latest/debian-13-genericcloud-amd64.qcow2}"
IMAGE_DIR="${IMAGE_DIR:-/var/lib/vz/template/cloud}"

[ "$(id -u)" = 0 ] || { echo "Run as root on the Proxmox host."; exit 1; }
command -v qm >/dev/null || { echo "qm not found: run this on the Proxmox host."; exit 1; }
[ -s "$SSH_KEY" ] || { echo "SSH_KEY file '$SSH_KEY' is missing or empty. Point it at your public key."; exit 1; }
if qm status "$VMID" >/dev/null 2>&1; then echo "VM $VMID already exists. Set VMID=..."; exit 1; fi

mkdir -p "$IMAGE_DIR"
IMAGE="$IMAGE_DIR/$(basename "$IMAGE_URL")"
if [ ! -s "$IMAGE" ]; then
  echo "Downloading $(basename "$IMAGE")..."
  wget -q --show-progress -O "$IMAGE.part" "$IMAGE_URL" && mv "$IMAGE.part" "$IMAGE"
fi

echo "Creating VM $VMID ($NAME)..."
qm create "$VMID" --name "$NAME" --ostype l26 \
  --cores "$CORES" --cpu host --memory "$MEMORY_MB" --balloon 0 \
  --net0 "virtio,bridge=$BRIDGE" \
  --scsihw virtio-scsi-single --agent enabled=1 \
  --serial0 socket --vga serial0 --onboot 1
qm set "$VMID" --scsi0 "$STORAGE:0,import-from=$IMAGE,discard=on,ssd=1,iothread=1"
qm resize "$VMID" scsi0 "${DISK_GB}G"
qm set "$VMID" --ide2 "$STORAGE:cloudinit" --boot order=scsi0
qm set "$VMID" --ciuser "$CI_USER" --sshkeys "$SSH_KEY" --ipconfig0 "$IPCONFIG"
qm start "$VMID"

echo
echo "VM $VMID started. First boot takes about a minute (cloud-init upgrades packages)."
echo "Find its IP in your router's DHCP list, or after setup with: qm guest cmd $VMID network-get-interfaces"
echo "Then copy 2-setup-vm.sh to it and run it:"
echo "  scp 2-setup-vm.sh $CI_USER@<vm-ip>:"
echo "  ssh $CI_USER@<vm-ip> 'sudo bash 2-setup-vm.sh'"
