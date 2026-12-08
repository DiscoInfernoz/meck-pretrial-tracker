"""Collects arrests and jail stays from the Mecklenburg County Sheriff's public
Arrest/Inmate Inquiry (mecksheriffweb.mecklenburgcountync.gov).

The site keeps about three years of records. We collect one arrest date at a
time, politely (one request at a time, with a delay), and store only the
fields needed for system-level analysis.

Usage:
    python -m app.collector daily            # yesterday + today, refresh open stays
    python -m app.collector backfill --days 30
    python -m app.collector day 2026-12-01
"""
import argparse
import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import db

BASE = os.environ.get("MCSO_BASE", "https://mecksheriffweb.mecklenburgcountync.gov")
DELAY = float(os.environ.get("REQUEST_DELAY", "0.5"))
USER_AGENT = os.environ.get(
    "USER_AGENT", "MeckPretrialTracker/0.1 (public-records research; low-rate daily crawl)"
)
LOCAL_TZ = ZoneInfo("America/New_York")
PAGE_SIZE = 100

log = logging.getLogger("collector")


class Client:
    def __init__(self, delay: float = DELAY):
        self.delay = delay
        self.requests = 0
        self._last = 0.0

    def get(self, path: str, params: dict):
        wait = self._last + self.delay - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        url = f"{BASE}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "X-Requested-With": "XMLHttpRequest",
                     "Accept": "application/json"},
        )
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    body = resp.read()
                self.requests += 1
                self._last = time.monotonic()
                return json.loads(body)
            except Exception as exc:  # network blips, 5xx, HTML error pages
                if attempt == 3:
                    raise
                backoff = 2 ** (attempt + 1)
                log.warning("GET %s failed (%s); retrying in %ss", path, exc, backoff)
                time.sleep(backoff)


# ---------- parsing helpers ----------

_DOTNET_DATE = re.compile(r"/Date\((-?\d+)")


def parse_dotnet(value):
    """'/Date(1757562550000)/' -> aware UTC datetime, or None."""
    if not value:
        return None
    m = _DOTNET_DATE.search(str(value))
    if not m:
        return None
    ms = int(m.group(1))
    if ms <= 0:  # .NET MinValue / unset
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="minutes") if dt else None


def parse_mdy(value):
    try:
        return datetime.strptime(value.strip(), "%m/%d/%Y").date()
    except (AttributeError, ValueError):
        return None


def age_on(dob, on: date):
    if not dob:
        return None
    d = dob.astimezone(LOCAL_TZ).date()
    return on.year - d.year - ((on.month, on.day) < (d.month, d.day))


def money(value):
    try:
        return float(str(value).replace(",", "").replace("$", "").strip())
    except ValueError:
        return None


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------- collection ----------

def search_arrests(client: Client, day: date):
    """All arrest rows for one date, de-duplicated by arrest number."""
    rows, page = [], 1
    while True:
        data = client.get("/Arrest/_Search", {
            "lastName": "", "firstName": "", "pid": "", "arrestNum": "",
            "arrestDate": day.strftime("%m/%d/%Y"), "last24": "false",
            "max": PAGE_SIZE, "page": page,
        }) or []
        rows.extend(data)
        total = int(data[0].get("TotalRows") or 0) if data else 0
        if not data or page * PAGE_SIZE >= total:
            break
        page += 1
    return rows


def collect_day(conn, client: Client, day: date):
    rows = search_arrests(client, day)
    pids = {int(r["PID"]) for r in rows if r.get("PID")}
    arrests = {r["ArrestNumber"]: r for r in rows if r.get("ArrestNumber")}

    for arrest_num, row in arrests.items():
        known = conn.execute("SELECT 1 FROM arrests WHERE arrest_num=?", (arrest_num,)).fetchone()
        if known:
            continue
        pid = int(row["PID"])
        # The public details endpoint returns no arresting agency (always blank),
        # and everything else in it is personal data we don't keep, so skip it.
        charges = client.get("/Arrest/_Charges", {"arrestNum": arrest_num}) or []
        arrest_date = parse_mdy(row.get("ArrestedDate")) or day
        conn.execute(
            "INSERT OR REPLACE INTO arrests VALUES (?,?,?,?,?)",
            (arrest_num, pid, arrest_date.isoformat(),
             None, now_iso()),
        )
        conn.execute("DELETE FROM charges WHERE arrest_num=?", (arrest_num,))
        for i, c in enumerate(charges):
            conn.execute(
                "INSERT OR REPLACE INTO charges VALUES (?,?,?,?,?,?,?,?,?)",
                (arrest_num, int(c.get("SequenceNum") or i),
                 (c.get("Description") or "").strip() or None,
                 (c.get("ArrestType") or "").strip() or None,
                 (c.get("BondType") or "").strip() or None,
                 money(c.get("BondAmount")),
                 (c.get("Process") or "").strip() or None,
                 (c.get("CaseNumber") or "").strip() or None,
                 (c.get("MagistrateInitials") or "").strip() or None),
            )
        conn.commit()

    for pid in pids:
        collect_person_stays(conn, client, pid)

    conn.execute("INSERT OR REPLACE INTO collected_days VALUES (?,?,?)",
                 (day.isoformat(), len(arrests), now_iso()))
    conn.commit()
    log.info("%s: %d arrests, %d people, %d requests so far", day, len(arrests), len(pids),
             client.requests)
    return len(arrests)


def collect_person_stays(conn, client: Client, pid: int):
    """Every jail stay for one person in the 3-year window. Released stays are
    fetched once and cached; active stays are refreshed."""
    stays = client.get("/Inmate/_Search", {
        "pid": pid, "jid": "", "activeOnly": "false", "firstName": "", "lastName": "",
        "prisType": "", "max": PAGE_SIZE, "page": 1,
    }) or []
    for s in stays:
        jid = s.get("JID")
        if not jid:
            continue
        active = (s.get("IsActive") or "").upper() == "Y"
        row = conn.execute("SELECT released_at, is_active FROM stays WHERE jid=?", (jid,)).fetchone()
        if row and row["released_at"] and not active:
            continue  # closed stay already stored
        fetch_stay(conn, client, pid, jid, s.get("ArrestNumber"), active)


def fetch_stay(conn, client: Client, pid: int, jid: str, arrest_num, active: bool):
    summ = client.get("/Inmate/_Summary", {"pid": pid, "jid": jid}) or {}
    committed = parse_dotnet(summ.get("Committed") or summ.get("TimeIn"))
    released = parse_dotnet(summ.get("Released") or summ.get("TimeOut"))
    if active:
        released = None
    age = age_on(parse_dotnet(summ.get("DOB")), committed.astimezone(LOCAL_TZ).date()) \
        if committed else None
    conn.execute(
        "INSERT OR REPLACE INTO stays VALUES (?,?,?,?,?,?,?,?,?)",
        (jid, pid, (arrest_num or summ.get("ArrestNumber") or None), iso(committed),
         iso(released), (summ.get("ImprisonmentStatus") or "").strip() or None, age,
         1 if active else 0, now_iso()),
    )
    conn.commit()


def refresh_active(conn, client: Client):
    """Re-check people still in custody so release times get filled in."""
    pids = [r["pid"] for r in conn.execute(
        "SELECT DISTINCT pid FROM stays WHERE is_active=1 OR released_at IS NULL")]
    for pid in pids:
        collect_person_stays(conn, client, pid)
    log.info("refreshed %d people with open stays", len(pids))


def run(days, refresh=True):
    conn = db.connect()
    client = Client()
    run_id = conn.execute("INSERT INTO runs (started_at, days) VALUES (?,?)",
                          (now_iso(), ",".join(d.isoformat() for d in days))).lastrowid
    conn.commit()
    error = None
    try:
        for d in days:
            collect_day(conn, client, d)
        if refresh:
            refresh_active(conn, client)
    except Exception as exc:
        error = repr(exc)
        log.exception("collection failed")
    conn.execute("UPDATE runs SET finished_at=?, requests=?, error=? WHERE id=?",
                 (now_iso(), client.requests, error, run_id))
    conn.commit()
    conn.close()
    if error:
        raise RuntimeError(error)


def daily():
    today = datetime.now(LOCAL_TZ).date()
    run([today - timedelta(days=2), today - timedelta(days=1), today])


def backfill(n_days: int, skip_collected=True):
    today = datetime.now(LOCAL_TZ).date()
    conn = db.connect()
    done = {r["day"] for r in conn.execute("SELECT day FROM collected_days")}
    conn.close()
    days = [today - timedelta(days=i) for i in range(n_days, 0, -1)]
    # Re-collect the most recent two days even if seen: late entries show up.
    days = [d for d in days if not (skip_collected and d.isoformat() in done
                                    and (today - d).days > 2)]
    run(days)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("daily")
    b = sub.add_parser("backfill")
    b.add_argument("--days", type=int, default=30)
    d = sub.add_parser("day")
    d.add_argument("date")
    a = p.parse_args()
    if a.cmd == "daily":
        daily()
    elif a.cmd == "backfill":
        backfill(a.days)
    else:
        run([date.fromisoformat(a.date)])


if __name__ == "__main__":
    main()
