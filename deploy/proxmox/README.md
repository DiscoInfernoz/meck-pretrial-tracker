# Proxmox setup

Creates a small Debian 13 VM and runs the private arrest archive in Docker.
The public dashboard is optional.

**VM size:** 2 vCPU, 2 GB RAM, 40 GB disk. The full 3-year archive needs about
6–7 GB (photos plus database), and the rest covers the OS, Docker and 7 days of
database backups. The work is light; most of the time it waits between polite
requests.

**Keys:** no API keys and no AI services. The only credential is a read-only
GitHub deploy key, created on the VM by script 2.

## Steps

**1. On the Proxmox host** (Proxmox VE 8; shell as root). Copy
`1-create-vm.sh` to the host, then run it, pointing `SSH_KEY` at the public
key you log in with:

```bash
SSH_KEY=/root/.ssh/authorized_keys bash 1-create-vm.sh
```

Optional overrides: `VMID=210`, `STORAGE=local-zfs`, `BRIDGE=vmbr1`, and
`IPCONFIG="ip=192.168.1.50/24,gw=192.168.1.1"` for a static IP.

**2. On the VM.** Wait about a minute for first boot. Find the VM's IP in
your router, or set a static one above. Copy the setup script over and run it:

```bash
scp 2-setup-vm.sh meck@<vm-ip>:
```

```bash
ssh -t meck@<vm-ip> 'sudo bash 2-setup-vm.sh'
```

It installs Docker and prints a deploy key. Add the key on GitHub under
**DiscoInfernoz/meck-pretrial-tracker → Settings → Deploy keys → Add deploy
key**, with write access **unchecked**, then press Enter. It clones the
`personal-archive` branch to `/opt/meck` and starts the archive.

To also run the public dashboard on port 8080:

```bash
ssh -t meck@<vm-ip> 'sudo DEPLOY_TRACKER=1 bash 2-setup-vm.sh'
```

**3. Check progress** (from the VM):

```bash
sudo docker compose -f /opt/meck/docker-compose.archive.yml exec archiver python -m archive status
```

```bash
sudo docker logs -f meck-arrest-archive
```

## After setup

- **Update to the latest code:** `sudo meck-update`
- **Database backups:** nightly at 03:15 to `/var/backups/meck`, keeping 7. The
  copies are safe to take while the archive runs.
- **Photos and everything else:** add the VM to a Proxmox backup job
  (Datacenter → Backup → Add, mode **Snapshot**), ideally to Proxmox Backup
  Server or a different disk.
- **Browse the data:** `sudo sqlite3 /opt/meck/archive-data/archive.db`, or
  copy the file to your PC and open it in DB Browser for SQLite. Copy it from
  a backup in `/var/backups/meck` so you don't lock the live one.
- **Keep it private:** the archive opens no ports. If you enable the dashboard,
  keep port 8080 on your LAN, or put it behind a reverse proxy or Cloudflare
  Tunnel before making it public.
