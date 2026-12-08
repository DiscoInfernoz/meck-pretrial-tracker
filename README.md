# Mecklenburg Pretrial Release Tracker

A dashboard showing how quickly people arrested in Mecklenburg County, NC are
released, on what terms, and how often they are booked again. Data comes from
the Sheriff's public Arrest Inquiry and Inmate Inquiry
(`mecksheriffweb.mecklenburgcountync.gov`), collected once a day.

Standard-library Python only. Data is stored in a single SQLite file.

## What it measures

- Hours from jail booking to release, by charge category (violent felony, other
  felony, misdemeanor, traffic, order/process only)
- Release conditions: the most restrictive bond type on each arrest
- Share of violent felony arrests released within 24 hours
- Bookings that started within 30 days of the same person's previous release
- Prior bookings per arrest, from the Sheriff's 3-year record
- Repeat bookings, shown by anonymous ID only

## Privacy

Names, addresses, dates of birth and mugshots are **never stored**. The Sheriff's
person ID (PID) is kept server-side so records can be refreshed, and is never
sent to the browser. People are shown as `P-XXXXXX`, an HMAC of the PID made
with a secret salt in `data/anon_salt`. Keep that file private and back it up
along with the database: if it's lost, the anonymous IDs change.

## Run locally

```bash
python3 -m app.collector backfill --days 14   # about 3 minutes per day of data
```

```bash
python3 -m app.server                         # http://localhost:8080
```

The server also runs the daily collection at `COLLECT_HOUR` (default 6 AM
Eastern). Python 3.9 or later.

## Run with Docker

```bash
docker compose up -d --build
```

To backfill inside the container:

```bash
docker compose exec tracker python -m app.collector backfill --days 30
```

Data is stored in `./data` on the host.

| Env var | Default | Meaning |
|---|---|---|
| `PORT` | 8080 | HTTP port |
| `COLLECT_HOUR` | 6 | Hour (Eastern) of the daily collection |
| `COLLECT_ON_START` | 0 (1 in compose) | Collect once when the server starts |
| `DISABLE_SCHEDULER` | 0 | Set to 1 to serve without collecting |
| `REQUEST_DELAY` | 0.5 | Seconds between requests to the Sheriff's site |
| `DATA_DIR` | ./data | Where the SQLite file and salt live |

## Hosting on Proxmox

Any of these work. The app needs about 100 MB of RAM, very little CPU, and
outbound HTTPS to the Sheriff's site.

1. **Docker in an LXC container (recommended).** Create a Debian 12 LXC
   (1 core, 512 MB RAM, 4 GB disk) with **nesting** enabled under
   Options → Features. Install Docker, copy this folder over, and run
   `docker compose up -d --build`.
2. **Plain LXC, no Docker.** Create a Debian 12 LXC and install `python3`. Copy
   the folder to `/opt/meck-tracker` and add a systemd unit:
   ```ini
   [Unit]
   Description=Mecklenburg Pretrial Tracker
   After=network-online.target
   [Service]
   WorkingDirectory=/opt/meck-tracker
   Environment=DATA_DIR=/opt/meck-tracker/data PORT=8080
   ExecStart=/usr/bin/python3 -m app.server
   Restart=always
   User=www-data
   [Install]
   WantedBy=multi-user.target
   ```
3. **A VM** running Docker, if you already have one.

**Making it public.** Put a reverse proxy in front for HTTPS: Caddy, Nginx Proxy
Manager or Traefik. Alternatively, use a Cloudflare Tunnel so you don't have to
open ports on your router. Back up `data/` (the database and `anon_salt`) with
Proxmox Backup Server or a vzdump schedule.

## Data caveats

- The Sheriff keeps about 3 years of records and removes expunged ones. History
  before collection began is limited to that window. For older data, file a
  public records request with MCSO or license the NCAOC criminal extracts.
- The public data has no arresting agency (the field is always blank) and, in
  practice, no magistrate initials.
- "Violent felony" is a keyword match on felony charge descriptions
  (`app/metrics.py`, `VIOLENT`). It is an approximation, not a legal definition.
- An arrest is not a conviction. Case outcomes would need NC eCourts or NCAOC data.
- These are undocumented internal endpoints of the Sheriff's site. They may
  change without notice. Keep the request rate low.
