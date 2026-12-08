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
python3 -m app.collector backfill --days 14   # about 3-5 minutes per day of data
```

```bash
python3 -m app.server                         # http://localhost:8080
```

The server also runs the daily collection at `COLLECT_HOUR` (default 6 AM
Eastern). Python 3.9 or later.

## Collecting the full 3-year history

The Sheriff keeps about 3 years online (about 1,100 arrest days). A full
backfill is roughly 2 days of crawling at the default 0.5 s delay, so it is
built to run in chunks and to survive being stopped at any point:

```bash
python3 -m app.collector backfill --all --max-hours 6     # run as often as you like
python3 -m app.collector backfill --all --max-requests 20000
python3 -m app.collector status                           # how far along it is
```

- Each finished day, each arrest and each stay is committed as it is fetched.
  Ctrl-C, `docker stop`, a reboot or a crash loses at most the request in
  flight; the next run picks up where the last one stopped. Ctrl-C once stops
  after the current request, twice stops immediately.
- A person's full stay history is fetched once and checkpointed
  (`people.stays_fetched_at`), so people arrested many times aren't
  re-crawled for every arrest. Closed stays are never fetched again.
- `--order oldest` (the default) collects the oldest days first, since those
  are the next to drop out of the Sheriff's 3-year window.
- Items that still fail after retries are logged in `crawl_errors` and the day
  is marked with an error count. `backfill --all --retry-errors` re-collects
  those days. Five failed requests in a row stop the run (site down).
- Only one collector runs at a time per data folder (`data/collector.lock`).
  While a backfill runs, the server's scheduled daily collection is skipped.
- The daily run refreshes open stays from the in-custody roster (about 22
  requests) instead of re-checking every person in custody.

Other commands:

```bash
python3 -m app.collector day 2026-12-01     # one date
python3 -m app.collector check              # data-quality checks; exit 1 on errors
python3 -m app.collector migrate            # upgrade the schema (also automatic)
```

The schema is versioned (`schema_version` table, migrations in `app/db.py`).
Databases created by older versions upgrade automatically on first use.

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

The tests use a fake Sheriff server (`tests/fake_sheriff.py`) and synthetic
records; they make no network requests.

## Run with Docker

```bash
docker compose up -d --build
```

To backfill inside the container:

```bash
docker compose exec tracker python -m app.collector backfill --days 30
docker compose exec tracker python -m app.collector backfill --all --max-hours 6
docker compose exec tracker python -m app.collector status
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
