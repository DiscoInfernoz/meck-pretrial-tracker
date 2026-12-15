# Proxmox setup

Creates a small Debian 13 VM and runs the private arrest archive in Docker.
The public dashboard is optional.

**VM size:** 2 vCPU, 4 GB RAM, 40 GB disk (2 GB is too tight once the Datasette browser runs too). The full 3-year archive needs about
6–7 GB (photos plus database), and the rest covers the OS, Docker and 7 days of
database backups. The work is light; most of the time it waits between polite
requests.

**Keys:** none. No API keys, no AI services, and no GitHub key: the repository
is public, so the VM downloads the code over HTTPS. Collected data
(`archive-data/`) is git-ignored and never leaves the VM.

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

It installs Docker, clones the `personal-archive` branch to `/opt/meck`, starts
the archive and schedules the nightly backup. It's safe to run again if it
stops partway.

**Can't SSH in from your PC?** The VM only accepts the keys that were in the
Proxmox host's `/root/.ssh/authorized_keys` when it was created. Either connect
from the host (**pve1 → Shell**, then `ssh meck@<vm-ip>`), or add your PC's
public key under **VM → Cloud-Init → SSH public key**, click **Regenerate
Image**, and reboot the VM.

To also run the public dashboard on port 8080:

```bash
ssh -t meck@<vm-ip> 'sudo DEPLOY_TRACKER=1 bash 2-setup-vm.sh'
```

**3. Off-VM backups** (on the Proxmox host). The nightly database copies sit on
the VM's own disk, so also back up the whole VM (database *and* photos) to
other storage: a second disk, a NAS, or Proxmox Backup Server. Find the VM id
with `qm list` and the storage name with `pvesm status --content backup`. Copy
`3-backup-job.sh` to the host the same way as script 1, then:

```bash
VMID=<id> BACKUP_STORAGE=<storage> bash 3-backup-job.sh
```

It schedules a snapshot backup at 04:30 every night, keeping 7 daily, 4 weekly
and 6 monthly copies. It shows up under **Datacenter → Backup**, where you can
change it. Run one now with **Backup now** to check it works.

**4. Check progress** (from the VM):

```bash
sudo docker compose -f /opt/meck/docker-compose.archive.yml exec archiver python -m archive status
```

```bash
sudo docker logs -f meck-arrest-archive
```

## What runs by itself

| When | What |
|---|---|
| Continuously | Backfill, working back to 3 years ago, one day at a time, until done (about 5–7 days) |
| 23:30 nightly | Pull today and the 2 days before, refresh everyone in custody, retry items that failed |
| After the nightly pull | Rewrite the de-identified CSV exports |
| 03:15 nightly | Checked, compressed copy of the database to `/var/backups/meck` (keeps 7) |
| 04:30 nightly | Proxmox snapshot of the whole VM, if you ran step 3 |
| Weekly | Re-check archived days; delete records the Sheriff removed (expunctions) |

Once the backfill finishes, the nightly pull takes longer than at first (up to
1–2 hours), because everyone in custody, about 2,200 people, is re-checked.

Check on it any time:

```bash
sudo docker compose -f /opt/meck/docker-compose.archive.yml exec archiver python -m archive status
```

`failed_items_pending` counts records that failed and will be retried nightly.
`tail /var/log/meck-backup.log` shows the backup history.

## Exploring the data

**In your browser (live).** Open `http://<vm-ip>:8001` on any computer on your
home network. The home page ranks people by arrests, charges, felony charges
and jail bookings (last 30 days, 12 months or all 3 years); click a name for
their full history with booking photo, or a charge to see everyone arrested for
it. Underneath is [Datasette](https://datasette.io), a read-only viewer for
the live archive, names included: no account, nothing to install, and it can't
change the data. Scroll to **Queries** for ready-made searches:

| Query | What it shows |
|---|---|
| Find a person by name | People matching part of a name, with arrest counts |
| Person history | One person's arrests with charges, bond and hours in jail |
| Person's jail bookings | Their full 3-year booking record |
| Recent arrests | The last N days |
| Felony arrests released quickly | Felony arrests released within N hours |
| In jail now | Everyone archived who is still in custody |
| Most jail bookings | People booked 3 or more times in 3 years |
| What's new | Arrests added and releases recorded lately |
| Arrests per day | Daily totals |

Any table or result can be filtered, sorted, and downloaded as CSV. It has no
login, so anyone on your Wi-Fi can open it: never forward port 8001 on your
router or expose it to the internet.

**As files (de-identified).**

Every night the archive writes de-identified CSV files to
`/opt/meck/archive-data/exports/`:

| File | One row per |
|---|---|
| `arrests.csv` | Arrest: date, category, bond, booking and release time, hours to release, age, sex, race, prior bookings |
| `charges.csv` | Charge: description, class, felony/misdemeanor, bond type and amount |
| `stays.csv` | Jail stay: booking, release, hours in custody (the person's full 3-year history) |
| `DATA_DICTIONARY.md` | What every column means and how the files join |

They contain no names, birth dates, addresses, photos, arrest numbers, jail IDs
or case numbers. People and arrests have anonymous IDs that stay the same from
night to night, so the files join to each other. You can generate them any time
with `python -m archive export` (same `exec` command as above).

**Copy them to your PC.** On Windows, PowerShell has `scp` built in:

```bash
scp -r meck@<vm-ip>:/opt/meck/archive-data/exports .
```

Or use WinSCP (free) to drag the folder across.

**Free tools that open them:**

- **Tableau Public** (free, Windows/Mac): Connect → Text file → `arrests.csv`,
  then add `charges.csv` and relate it on `arrest_id`. Workbooks you save in
  Tableau Public are **published openly on the web**. The CSVs are built for
  that, but never load the archive database itself.
- **Power BI Desktop** (free, Windows only; files stay on your PC): Get data → Text/CSV.
- **Excel, LibreOffice Calc or Google Sheets**: open a CSV directly; use pivot tables.
- **DB Browser for SQLite** (free): to look at the full archive, names
  included, open a copy from `/var/backups/meck` (gunzip it first), never the
  live file. Keep that copy on your own machine.

## Updating and the rest

- **Update to the latest code:** `sudo meck-update`
- **Keep it private:** the archive opens no ports. If you enable the dashboard,
  keep port 8080 on your LAN, or put it behind a reverse proxy or Cloudflare
  Tunnel before making it public.
- **Restore a database copy:** stop the archive (`sudo docker compose -f
  /opt/meck/docker-compose.archive.yml stop`), `gunzip` a copy from
  `/var/backups/meck` over `/opt/meck/archive-data/archive.db`, delete any
  `archive.db-wal` and `archive.db-shm` next to it, then start the archive again.
