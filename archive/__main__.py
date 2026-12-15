"""Command line and long-running scheduler for the private arrest archive.

    python -m archive run                  # scheduler: nightly pull + continuous backfill
    python -m archive daily                # pull today and the last 2 days now
    python -m archive backfill [--max-hours 6] [--max-days N]
    python -m archive day 2026-12-01       # (re)archive one date
    python -m archive verify [--max-days N]
    python -m archive status
    python -m archive export               # de-identified CSVs for Tableau etc.

Env: ARCHIVE_DIR (data folder), DAILY_AT (HH:MM local, default 23:30),
     REQUEST_DELAY (seconds, default 0.5), PURGE_REMOVED (1/0),
     VERIFY_EVERY_DAYS (default 7), BACKFILL_CHUNK_HOURS (default 1).
"""
import argparse
import json
import logging
import os
import time
from datetime import date, datetime, timedelta

from . import archiver, export, store


def _next_daily(now):
    hh, mm = (int(x) for x in os.environ.get("DAILY_AT", "23:30").split(":"))
    nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return nxt if nxt > now else nxt + timedelta(days=1)


def run_forever():
    """One worker, one request at a time: the nightly pull always wins; in the
    meantime the backfill works backward in chunks until 3 years are archived;
    every VERIFY_EVERY_DAYS it re-checks archived days for removed records."""
    log = logging.getLogger("archive.run")
    chunk = float(os.environ.get("BACKFILL_CHUNK_HOURS", "1"))
    verify_every = timedelta(days=float(os.environ.get("VERIFY_EVERY_DAYS", "7")))
    next_daily = _next_daily(datetime.now(archiver.LOCAL_TZ))
    last_verify = datetime.now(archiver.LOCAL_TZ)
    log.info("nightly pull scheduled for %s", next_daily.isoformat())
    while True:
        now = datetime.now(archiver.LOCAL_TZ)
        try:
            if now >= next_daily:
                next_daily = _next_daily(now + timedelta(minutes=1))
                try:
                    archiver.daily()
                finally:
                    # Export even if part of the pull failed: new backfill
                    # days still belong in the files.
                    try:
                        export.export()
                    except Exception:
                        log.exception("export failed")
                log.info("next nightly pull at %s", next_daily.isoformat())
                continue
            if now - last_verify >= verify_every:
                archiver.verify()
                last_verify = datetime.now(archiver.LOCAL_TZ)
                continue
            conn = store.connect()
            pending = archiver.next_backfill_day(conn)
            conn.close()
            if pending:
                hours_left = (next_daily - now).total_seconds() / 3600
                archiver.backfill(max_hours=max(0.05, min(chunk, hours_left)))
                continue
        except Exception:
            log.exception("job failed; retrying in 10 minutes")
            time.sleep(600)
            continue
        time.sleep(min(600, max(5, (next_daily - datetime.now(archiver.LOCAL_TZ)).total_seconds())))


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="python -m archive")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("daily")
    sub.add_parser("status")
    sub.add_parser("export")
    b = sub.add_parser("backfill")
    b.add_argument("--max-hours", type=float)
    b.add_argument("--max-requests", type=int)
    b.add_argument("--max-days", type=int)
    d = sub.add_parser("day")
    d.add_argument("date")
    v = sub.add_parser("verify")
    v.add_argument("--max-days", type=int)
    a = p.parse_args()

    if a.cmd == "run":
        run_forever()
    elif a.cmd == "daily":
        archiver.daily()
    elif a.cmd == "backfill":
        archiver.backfill(a.max_hours, a.max_requests, a.max_days)
    elif a.cmd == "day":
        archiver._run("day", lambda conn, client: archiver.archive_day(
            conn, client, date.fromisoformat(a.date), refresh=True) and 1)
    elif a.cmd == "export":
        print(json.dumps(export.export(), indent=2))
    elif a.cmd == "verify":
        archiver.verify(a.max_days)
    else:
        print(json.dumps(archiver.status(), indent=2))


if __name__ == "__main__":
    main()
