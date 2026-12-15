# Private arrest archive

A personal archive of everything the Mecklenburg County Sheriff publishes in its
Arrest Inquiry and Inmate Inquiry: names, aliases, dates of birth, physical
descriptions, addresses when listed, booking photos, arrest charges with bond,
and every jail stay with its charges, court dates and sentences. It is separate
from the public tracker in `app/` and shares no data with it.

**Keep it private.** Its only web interface is a read-only Datasette browser on
port 8001 for your home network (see `deploy/proxmox/README.md`). Don't expose
that port, the database or the `archive-data/` folder to the internet.

## What it does

1. **Nightly pull** (`DAILY_AT`, default 23:30 Eastern): archives today and the
   two days before in full. Late-entered arrests and charge updates appear after
   the fact. It also refreshes everyone still in custody, so release times get
   recorded.
2. **Backfill**: works backward from yesterday, one day at a time, until it
   reaches the Sheriff's 3-year retention limit. It is resumable: each finished
   day is recorded in `days`, so stopping and restarting loses nothing. The
   scheduler runs it in 1-hour chunks between nightly pulls.
3. **Failed items**: an arrest or person that still fails after retries is
   logged in `failed_items` and retried each night, so one bad record can't
   stall the backfill. If most of a day fails (the site is down), the day isn't
   marked done and is tried again later.
4. **Export** (after each nightly pull): de-identified CSVs for Tableau, Excel,
   Power BI and similar, in `archive-data/exports/`. See `deploy/proxmox/README.md`.
5. **Verify** (weekly): re-searches every archived day. An arrest that has
   vanished from the Sheriff's site inside the 3-year window was most likely
   **expunged**. By default the archive deletes it, along with its photo and
   linked jail stays, and logs only the arrest number in `removals`. Arrests
   that leave because they turned 3 years old are kept. If the search comes
   back empty, or more than a quarter of a day's arrests vanish at once
   (`VERIFY_MAX_MISSING`), it's treated as a site glitch and nothing is deleted.

## Run with Docker (Proxmox LXC or VM)

```bash
docker compose -f docker-compose.archive.yml up -d --build
```

Check progress:

```bash
docker compose -f docker-compose.archive.yml exec archiver python -m archive status
```

Data goes to `./archive-data/`: `archive.db` plus a `photos/` folder.

## Run without Docker

Python 3.9 or later, standard library only:

```bash
python3 -m archive run
```

Other commands:

```bash
python3 -m archive daily
```

```bash
python3 -m archive backfill --max-hours 6
```

```bash
python3 -m archive day 2026-12-01
```

```bash
python3 -m archive verify
```

```bash
python3 -m archive status
```

```bash
python3 -m archive export
```

Tests (no network): `python3 -m unittest discover -s tests -t .`

Instead of `run`, you can use cron: `30 23 * * * cd /opt/meck && python3 -m archive daily`.
Add a second cron line for `backfill --max-hours 20` until `status` shows 0 days remaining.

## Settings

| Env var | Default | Meaning |
|---|---|---|
| `ARCHIVE_DIR` | `./archive-data` | Database and photos location |
| `DAILY_AT` | `23:30` | Nightly pull time (Eastern) |
| `REQUEST_DELAY` | `0.5` | Seconds between requests. Don't go much lower. |
| `BACKFILL_CHUNK_HOURS` | `1` | Backfill slice length between scheduler checks |
| `VERIFY_EVERY_DAYS` | `7` | How often to re-check archived days |
| `PURGE_REMOVED` | `1` | Delete records the Sheriff removes inside the 3-year window |
| `VERIFY_MAX_MISSING` | `0.25` | Above this share of a day missing at once, delete nothing |

## Expected size and time

Measured on one real day: 73 arrests, about 900 requests, about 9 minutes,
3.7 MB of photos, 1.7 MB of database. Later days are somewhat faster, because
people already archived aren't re-fetched in full.

- **Full 3-year backfill:** about 1,100 days, roughly 5–7 days of continuous running.
- **Disk:** about 4–5 GB for photos plus about 2 GB for the database.
- **Ongoing:** about 10–15 minutes a night at first; up to 1–2 hours once the
  archive is full, because everyone in custody (about 2,200 people) is re-checked.

## Tables

| Table | Contents |
|---|---|
| `people` | One row per person (PID): latest name, DOB, race, sex, height, weight, address |
| `arrests` | One row per arrest, with name and physical details at the time, and the raw search and details JSON |
| `arrest_charges` | Charges per arrest: description, class, bond type and amount, case number |
| `stays` | Jail bookings: booking and release time, status, housing, raw summary JSON |
| `stay_charges` | Charges per stay: disposition, bail, court, court date, offense code |
| `stay_sentences` | Sentence records per stay |
| `photos` | Booking photo index (files under `photos/`) with SHA-256 |
| `days`, `runs`, `removals` | Progress, run log, records that disappeared |
| `failed_items` | Items that failed after retries, awaiting the nightly retry |

Every row keeps the Sheriff's original JSON in `raw_json`, `search_json` or
`details_json`, so fields not broken out into columns are still there.

## Notes

- Address and arresting agency are blank at the source for most records.
- A few arrests have no photo available; `status` counts them.
- If you ever share anything from this archive, an arrest is not a conviction.
  NC also restricts publishing booking photos for commercial or
  removal-fee purposes. Check current law before publishing names or photos.
