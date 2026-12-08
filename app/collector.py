"""Collects arrests and jail stays from the Mecklenburg County Sheriff's public
Arrest/Inmate Inquiry (mecksheriffweb.mecklenburgcountync.gov).

The site keeps about three years of records. We collect one arrest date at a
time, politely (one request at a time, with a delay), and store only the
fields needed for system-level analysis.

Long crawls are resumable. Every unit of work (one arrest's charges, one stay
summary, one person's stay list, one finished day) is committed as soon as it
is done, so a crawl can be stopped at any point (Ctrl-C, SIGTERM, a power cut)
and the next run picks up where it left off:

- `collected_days` marks finished days; they are skipped on the next backfill.
- `arrests` already stored aren't fetched again.
- `people.stays_fetched_at` records when a person's full 3-year stay list was
  last fetched. A person fetched after an arrest day is not fetched again for
  that day, so someone arrested 20 times costs one stay-list fetch, not 20.
- Closed stays are fetched once and never again.

Usage:
    python -m app.collector daily            # last 3 days + refresh open stays
    python -m app.collector backfill --days 30
    python -m app.collector backfill --all --max-hours 6
    python -m app.collector day 2026-12-01
    python -m app.collector status
    python -m app.collector check
"""
import argparse
import contextlib
import json
import logging
import os
import random
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import db

BASE = os.environ.get("MCSO_BASE", "https://mecksheriffweb.mecklenburgcountync.gov")
DELAY = float(os.environ.get("REQUEST_DELAY", "0.5"))
USER_AGENT = os.environ.get(
    "USER_AGENT", "MeckPretrialTracker/0.2 (public-records research; low-rate crawl)"
)
LOCAL_TZ = ZoneInfo("America/New_York")
PAGE_SIZE = 100
RETENTION_DAYS = 3 * 365 + 1   # the sheriff keeps about 3 years online
RECENT_DAYS = 2                # days this recent are always re-collected (late entries)
FRESH_MARGIN_DAYS = 2          # a stay list fetched this long after an arrest day covers it
MAX_CONSECUTIVE_FAILURES = 5   # this many failed requests in a row aborts the run

log = logging.getLogger("collector")


# ---------- stopping ----------

class StopCrawl(Exception):
    """Raised to end a run cleanly (budget reached or signal received).
    Everything already committed stays; the next run resumes."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class TooManyFailures(Exception):
    """The site looks down or is refusing us; stop instead of hammering it."""


class CollectorBusy(Exception):
    """Another collector process holds the lock."""


class Budget:
    """Limits for one run: wall-clock hours and/or number of HTTP requests.
    `stop_requested` is set by the SIGTERM/SIGINT handler."""

    def __init__(self, max_hours=None, max_requests=None, clock=time.monotonic):
        self.clock = clock
        self.deadline = clock() + max_hours * 3600 if max_hours else None
        self.max_requests = max_requests
        self.stop_requested = None

    def check(self, requests_made: int):
        if self.stop_requested:
            raise StopCrawl(self.stop_requested)
        if self.max_requests is not None and requests_made >= self.max_requests:
            raise StopCrawl("max_requests")
        if self.deadline is not None and self.clock() >= self.deadline:
            raise StopCrawl("max_hours")


# ---------- HTTP ----------

class HttpError(Exception):
    def __init__(self, status, msg=""):
        super().__init__(f"HTTP {status} {msg}".strip())
        self.status = status


def _retryable(exc) -> bool:
    if isinstance(exc, HttpError):
        return exc.status in (408, 425, 429) or exc.status >= 500
    return True  # timeouts, resets, DNS blips, HTML error pages (bad JSON)


class Client:
    """Sequential, rate-limited JSON client with retry and backoff.

    `requests` counts every HTTP attempt (including failed ones), since that is
    what the sheriff's server sees; `max_requests` budgets use the same count.
    """

    def __init__(self, delay: float = DELAY, budget: Budget = None, attempts: int = 5,
                 backoff_base: float = 2.0, backoff_max: float = 120.0,
                 opener=None, sleep=time.sleep):
        self.delay = delay
        self.budget = budget or Budget()
        self.attempts = attempts
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.opener = opener or self._urlopen
        self.sleep = sleep
        self.requests = 0
        self.failures = 0              # requests that failed after all retries
        self.consecutive_failures = 0
        self._last = 0.0

    @staticmethod
    def _urlopen(url, headers, timeout):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            err = HttpError(e.code, e.reason)
            err.retry_after = e.headers.get("Retry-After") if e.headers else None
            raise err from None

    def get(self, path: str, params: dict):
        url = f"{BASE}{path}?{urllib.parse.urlencode(params)}"
        headers = {"User-Agent": USER_AGENT, "X-Requested-With": "XMLHttpRequest",
                   "Accept": "application/json"}
        for attempt in range(self.attempts):
            self.budget.check(self.requests)
            wait = self._last + self.delay - time.monotonic()
            if wait > 0:
                self.sleep(wait)
            try:
                self.requests += 1
                body = self.opener(url, headers, 60)
                data = json.loads(body)
            except Exception as exc:
                self._last = time.monotonic()
                if attempt == self.attempts - 1 or not _retryable(exc):
                    self._failed()
                    raise
                backoff = min(self.backoff_max, self.backoff_base * 2 ** attempt)
                backoff += random.uniform(0, backoff / 4)
                retry_after = getattr(exc, "retry_after", None)
                if retry_after and str(retry_after).isdigit():
                    backoff = max(backoff, min(int(retry_after), 600))
                log.warning("GET %s failed (%s); retry %d/%d in %.0fs", path, exc,
                            attempt + 1, self.attempts - 1, backoff)
                self.sleep(backoff)
                continue
            self._last = time.monotonic()
            self.consecutive_failures = 0
            return data

    def _failed(self):
        self.failures += 1
        self.consecutive_failures += 1
        if self.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
            raise TooManyFailures(
                f"{self.consecutive_failures} requests in a row failed; stopping")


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


def clean(value):
    return (str(value).strip() or None) if value is not None else None


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def local_date(iso_ts: str) -> date:
    return datetime.fromisoformat(iso_ts).astimezone(LOCAL_TZ).date()


# ---------- crawl context ----------

class Crawl:
    """State shared by one run: connection, client, run id, error log."""

    def __init__(self, conn, client: Client, run_id=None):
        self.conn = conn
        self.client = client
        self.run_id = run_id
        self.errors = 0
        self.people_fetched = 0
        self.people_skipped = 0
        self.days_done = 0

    def record_error(self, kind, item, exc, day=None):
        self.errors += 1
        msg = repr(exc)[:500]
        log.warning("%s %s failed: %s", kind, item, msg)
        self.conn.rollback()  # drop any half-written item
        self.conn.execute(
            "INSERT INTO crawl_errors (run_id, at, day, kind, item, error) VALUES (?,?,?,?,?,?)",
            (self.run_id, now_iso(), day.isoformat() if day else None, kind, item, msg))
        self.conn.commit()


# Exceptions that end the run rather than being logged against one item.
FATAL = (StopCrawl, TooManyFailures, KeyboardInterrupt)


# ---------- collection ----------

def search_arrests(client: Client, day: date):
    """All arrest rows for one date."""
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


def unique_arrests(rows):
    """De-duplicate search rows by arrest number; drop rows without one."""
    out = {}
    for r in rows:
        num = clean(r.get("ArrestNumber"))
        if num and r.get("PID") and num not in out:
            out[num] = r
    return out


def store_arrest(conn, arrest_num, pid, arrest_date: date, charges):
    """Insert one arrest and its charges (caller commits)."""
    conn.execute(
        "INSERT OR REPLACE INTO arrests (arrest_num, pid, arrest_date, agency, fetched_at) "
        "VALUES (?,?,?,?,?)",
        (arrest_num, pid, arrest_date.isoformat(), None, now_iso()))
    conn.execute("DELETE FROM charges WHERE arrest_num=?", (arrest_num,))
    for i, c in enumerate(charges):
        seq = c.get("SequenceNum")
        conn.execute(
            "INSERT OR REPLACE INTO charges (arrest_num, seq, description, charge_class, "
            "bond_type, bond_amount, process, case_number, magistrate) VALUES (?,?,?,?,?,?,?,?,?)",
            (arrest_num, int(seq) if str(seq or "").isdigit() else i,
             clean(c.get("Description")), clean(c.get("ArrestType")),
             clean(c.get("BondType")), money(c.get("BondAmount")),
             clean(c.get("Process")), clean(c.get("CaseNumber")),
             clean(c.get("MagistrateInitials"))))


def person_is_fresh(conn, pid: int, day: date) -> bool:
    """True if this person's full stay list was fetched long enough after `day`
    that any booking from that day was already in it."""
    row = conn.execute("SELECT stays_fetched_at FROM people WHERE pid=?", (pid,)).fetchone()
    if not row or not row["stays_fetched_at"]:
        return False
    return local_date(row["stays_fetched_at"]) >= day + timedelta(days=FRESH_MARGIN_DAYS)


def collect_day(crawl: Crawl, day: date):
    conn, client = crawl.conn, crawl.client
    errors_before = crawl.errors
    rows = search_arrests(client, day)
    arrests = unique_arrests(rows)
    pids = sorted({int(r["PID"]) for r in arrests.values()})

    for arrest_num, row in arrests.items():
        if conn.execute("SELECT 1 FROM arrests WHERE arrest_num=?", (arrest_num,)).fetchone():
            continue
        try:
            # The public details endpoint has no arresting agency (always blank),
            # and everything else in it is personal data we don't keep, so skip it.
            charges = client.get("/Arrest/_Charges", {"arrestNum": arrest_num}) or []
            store_arrest(conn, arrest_num, int(row["PID"]),
                         parse_mdy(row.get("ArrestedDate")) or day, charges)
            conn.commit()
        except FATAL:
            raise
        except Exception as exc:
            crawl.record_error("arrest", arrest_num, exc, day)

    skipped = 0
    for pid in pids:
        if person_is_fresh(conn, pid, day):
            skipped += 1
            continue
        try:
            collect_person_stays(crawl, pid, day)
        except FATAL:
            raise
        except Exception as exc:
            crawl.record_error("person", f"pid:{pid}", exc, day)

    crawl.people_skipped += skipped
    day_errors = crawl.errors - errors_before
    conn.execute(
        "INSERT OR REPLACE INTO collected_days (day, arrests, collected_at, errors) "
        "VALUES (?,?,?,?)", (day.isoformat(), len(arrests), now_iso(), day_errors))
    conn.commit()
    crawl.days_done += 1
    log.info("%s: %d arrests, %d people (%d already current), %d errors, %d requests so far",
             day, len(arrests), len(pids), skipped, day_errors, client.requests)
    return len(arrests)


def list_person_stays(client: Client, pid: int):
    """The person's stays as listed by the inmate search (all pages)."""
    out, page = {}, 1
    while True:
        data = client.get("/Inmate/_Search", {
            "pid": pid, "jid": "", "activeOnly": "false", "firstName": "", "lastName": "",
            "prisType": "", "max": PAGE_SIZE, "page": page,
        }) or []
        for s in data:
            jid = clean(s.get("JID"))
            if jid and jid not in out:
                out[jid] = s
        total = int(data[0].get("TotalRows") or 0) if data else 0
        if not data or page * PAGE_SIZE >= total:
            return list(out.values())
        page += 1


def collect_person_stays(crawl: Crawl, pid: int, day: date = None):
    """Every jail stay for one person in the 3-year window. Closed stays are
    fetched once and kept; open or changed stays are re-fetched. The person's
    checkpoint is written only if every stay was handled."""
    conn, client = crawl.conn, crawl.client
    started = now_iso()
    listed = list_person_stays(client, pid)
    ok = True
    for s in listed:
        jid = clean(s["JID"])
        active = (s.get("IsActive") or "").upper() == "Y"
        row = conn.execute("SELECT released_at, is_active FROM stays WHERE jid=?",
                           (jid,)).fetchone()
        if row and ((row["released_at"] and not active) or (row["is_active"] and active)):
            # Closed and already stored, or still open and nothing new to learn.
            conn.execute("UPDATE stays SET seen_at=? WHERE jid=?", (started, jid))
            continue
        conn.commit()  # keep seen_at updates even if this fetch fails
        try:
            fetch_stay(conn, client, pid, jid, clean(s.get("ArrestNumber")), active)
            conn.commit()
        except FATAL:
            raise
        except Exception as exc:
            ok = False
            crawl.record_error("stay", jid, exc, day)
    if ok:
        conn.execute(
            "INSERT INTO people (pid, stays_fetched_at, stays_listed) VALUES (?,?,?) "
            "ON CONFLICT(pid) DO UPDATE SET stays_fetched_at=excluded.stays_fetched_at, "
            "stays_listed=excluded.stays_listed", (pid, started, len(listed)))
    conn.commit()
    crawl.people_fetched += 1


def fetch_stay(conn, client: Client, pid: int, jid: str, arrest_num, active):
    """Fetch and store one stay's summary (caller commits). `active=None` means
    'not known from a listing': treat the stay as open unless it has a release time."""
    summ = client.get("/Inmate/_Summary", {"pid": pid, "jid": jid}) or {}
    committed = parse_dotnet(summ.get("Committed") or summ.get("TimeIn"))
    released = parse_dotnet(summ.get("Released") or summ.get("TimeOut"))
    if active is None:
        active = released is None
    if active:
        released = None
    age = age_on(parse_dotnet(summ.get("DOB")), committed.astimezone(LOCAL_TZ).date()) \
        if committed else None
    ts = now_iso()
    conn.execute(
        "INSERT OR REPLACE INTO stays (jid, pid, arrest_num, committed_at, released_at, status, "
        "age, is_active, fetched_at, seen_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (jid, pid, arrest_num or clean(summ.get("ArrestNumber")), iso(committed),
         iso(released), clean(summ.get("ImprisonmentStatus")), age,
         1 if active else 0, ts, ts))


def fetch_roster(client: Client):
    """Every stay currently in custody, as {jid: pid}. Returns None if the
    roster looks incomplete (it can shift while being paged)."""
    out, page, total = {}, 1, 0
    while True:
        data = client.get("/Inmate/_Search", {
            "pid": "", "jid": "", "activeOnly": "true", "firstName": "", "lastName": "",
            "prisType": "", "max": PAGE_SIZE, "page": page,
        }) or []
        for s in data:
            jid = clean(s.get("JID"))
            if jid and s.get("PID"):
                out[jid] = int(s["PID"])
        total = max(total, int(data[0].get("TotalRows") or 0) if data else 0)
        if not data or page * PAGE_SIZE >= total:
            break
        page += 1
    if total and len(out) < 0.97 * total:
        log.warning("roster incomplete: %d of %d stays", len(out), total)
        return None
    return out


def refresh_active(crawl: Crawl, min_age_hours: float = 12):
    """Fill in release times for stays we have as open.

    Uses the in-custody roster (about 22 requests): open stays missing from it
    are re-fetched individually. Falls back to re-listing each person with an
    open stay if the roster is unavailable. People whose stays were fetched in
    the last `min_age_hours` are skipped either way."""
    conn, client = crawl.conn, crawl.client
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=min_age_hours)).isoformat()
    open_stays = conn.execute(
        "SELECT s.jid, s.pid, s.arrest_num FROM stays s LEFT JOIN people p ON p.pid=s.pid "
        "WHERE (s.is_active=1 OR s.released_at IS NULL) "
        "AND (p.stays_fetched_at IS NULL OR p.stays_fetched_at < ?)", (cutoff,)).fetchall()
    if not open_stays:
        return
    roster = None
    try:
        roster = fetch_roster(client)
    except FATAL:
        raise
    except Exception as exc:
        crawl.record_error("roster", None, exc)
    if roster is not None:
        gone = [s for s in open_stays if s["jid"] not in roster]
        for s in gone:
            try:
                fetch_stay(conn, client, s["pid"], s["jid"], s["arrest_num"], None)
                conn.commit()
            except FATAL:
                raise
            except Exception as exc:
                crawl.record_error("stay", s["jid"], exc)
        log.info("roster: %d in custody; %d of %d open stays left custody", len(roster),
                 len(gone), len(open_stays))
        return
    pids = sorted({s["pid"] for s in open_stays})
    for pid in pids:
        try:
            collect_person_stays(crawl, pid)
        except FATAL:
            raise
        except Exception as exc:
            crawl.record_error("person", f"pid:{pid}", exc)
    log.info("refreshed %d people with open stays", len(pids))


# ---------- runs ----------

@contextlib.contextmanager
def collector_lock():
    """One collector at a time per data directory (server scheduler vs. a
    manual backfill), so the sheriff's site never sees parallel crawls."""
    try:
        import fcntl
    except ImportError:  # not on Windows; run unlocked
        yield
        return
    db.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(db.DATA_DIR / "collector.lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CollectorBusy("another collector is running") from None
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def run(days, refresh=True, kind="days", budget: Budget = None, conn=None, client=None,
        lock=True):
    """Collect the given days in order, then (optionally) refresh open stays.
    Returns a dict describing the run. Raises RuntimeError if the run ended on
    an error (after recording it)."""
    with (collector_lock() if lock else contextlib.nullcontext()):
        return _run(days, refresh, kind, budget, conn, client)


def _run(days, refresh, kind, budget, conn, client):
    own_conn = conn is None
    conn = conn or db.connect()
    client = client or Client(budget=budget)
    run_id = conn.execute(
        "INSERT INTO runs (started_at, days, kind) VALUES (?,?,?)",
        (now_iso(), _days_label(days), kind)).lastrowid
    conn.commit()
    crawl = Crawl(conn, client, run_id)
    error, stop = None, "completed"
    try:
        for d in days:
            try:
                collect_day(crawl, d)
            except FATAL:
                raise
            except Exception as exc:  # e.g. the day's search failed after retries
                crawl.record_error("day", d.isoformat(), exc, d)
        if refresh:
            refresh_active(crawl)
    except StopCrawl as s:
        stop = s.reason
        log.info("stopping early (%s); progress is saved, run again to resume", s.reason)
    except KeyboardInterrupt:
        stop = "interrupted"
        log.info("interrupted; progress is saved, run again to resume")
    except Exception as exc:
        error, stop = repr(exc), "error"
        log.exception("collection failed")
    conn.rollback()
    conn.execute("UPDATE runs SET finished_at=?, requests=?, error=?, stop_reason=? WHERE id=?",
                 (now_iso(), client.requests, error, stop, run_id))
    conn.commit()
    result = {"run_id": run_id, "stop_reason": stop, "days_done": crawl.days_done,
              "days_planned": len(days), "requests": client.requests,
              "item_errors": crawl.errors, "people_fetched": crawl.people_fetched,
              "people_skipped": crawl.people_skipped}
    if own_conn:
        conn.close()
    log.info("run %d: %s", run_id, result)
    if error:
        raise RuntimeError(error)
    return result


def _days_label(days):
    if not days:
        return ""
    if len(days) <= 5:
        return ",".join(d.isoformat() for d in days)
    return f"{days[0].isoformat()}..{days[-1].isoformat()} ({len(days)} days)"


def daily(budget: Budget = None):
    today = datetime.now(LOCAL_TZ).date()
    return run([today - timedelta(days=i) for i in range(RECENT_DAYS, -1, -1)],
               kind="daily", budget=budget)


def plan_backfill(conn, today: date, n_days: int, order="oldest", retry_errors=False):
    """The days a backfill still needs, skipping finished ones. Days within
    RECENT_DAYS of today are always included (late entries appear)."""
    done = {r["day"]: r["errors"] for r in conn.execute("SELECT day, errors FROM collected_days")}
    days = []
    for i in range(n_days, 0, -1):
        d = today - timedelta(days=i)
        key = d.isoformat()
        if key in done and (today - d).days > RECENT_DAYS \
                and not (retry_errors and done[key]):
            continue
        days.append(d)
    if order == "newest":
        days.reverse()
    return days


def backfill(n_days: int, order="oldest", retry_errors=False, refresh=False,
             budget: Budget = None):
    today = datetime.now(LOCAL_TZ).date()
    conn = db.connect()
    days = plan_backfill(conn, today, n_days, order, retry_errors)
    conn.close()
    log.info("backfill: %d of %d days still to collect", len(days), n_days)
    return run(days, refresh=refresh, kind="backfill", budget=budget)


# ---------- CLI ----------

def _install_signal_handlers(budget: Budget):
    def handler(signum, _frame):
        name = signal.Signals(signum).name
        if budget.stop_requested:
            raise KeyboardInterrupt  # second signal: stop now
        log.info("%s received: finishing the current request, then stopping", name)
        budget.stop_requested = "signal"
    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGINT, handler)


def main(argv=None):
    from . import quality

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(prog="python -m app.collector")
    sub = p.add_subparsers(dest="cmd", required=True)

    def limits(sp):
        sp.add_argument("--max-hours", type=float, help="stop cleanly after this many hours")
        sp.add_argument("--max-requests", type=int, help="stop cleanly after this many requests")

    limits(sub.add_parser("daily", help="last 3 days, then refresh open stays"))
    b = sub.add_parser("backfill", help="collect past days, skipping finished ones")
    g = b.add_mutually_exclusive_group()
    g.add_argument("--days", type=int, default=30, help="how many days back (default 30)")
    g.add_argument("--all", action="store_true",
                   help=f"the sheriff's whole ~3-year window ({RETENTION_DAYS} days)")
    b.add_argument("--order", choices=["oldest", "newest"], default="oldest",
                   help="oldest first (default) saves days about to leave the 3-year window")
    b.add_argument("--retry-errors", action="store_true",
                   help="also re-collect finished days that recorded item errors")
    b.add_argument("--refresh", action="store_true",
                   help="refresh open stays afterwards (the daily run does this anyway)")
    limits(b)
    d = sub.add_parser("day", help="collect one date (YYYY-MM-DD)")
    d.add_argument("date")
    limits(d)
    sub.add_parser("status", help="coverage and recent runs")
    c = sub.add_parser("check", help="data-quality checks")
    c.add_argument("--long-days", type=int, default=730,
                   help="flag stays longer than this many days (default 730)")
    c.add_argument("--examples", type=int, default=5, help="example rows per check")
    sub.add_parser("migrate", help="upgrade the database schema and exit")
    a = p.parse_args(argv)

    if a.cmd == "status":
        print(quality.format_status(quality.status(db.connect())))
        return 0
    if a.cmd == "check":
        results = quality.checks(db.connect(), long_days=a.long_days, examples=a.examples)
        print(quality.format_checks(results))
        return 1 if any(r["severity"] == "error" and r["count"] for r in results) else 0
    if a.cmd == "migrate":
        conn = db.connect()
        print(f"schema version {db.schema_version(conn)}")
        return 0

    budget = Budget(max_hours=a.max_hours, max_requests=a.max_requests)
    _install_signal_handlers(budget)
    try:
        if a.cmd == "daily":
            daily(budget)
        elif a.cmd == "backfill":
            backfill(RETENTION_DAYS if a.all else a.days, a.order, a.retry_errors,
                     a.refresh, budget)
        else:
            run([date.fromisoformat(a.date)], budget=budget, kind="day")
    except CollectorBusy as exc:
        log.error("%s; try again later", exc)
        return 75  # EX_TEMPFAIL
    except RuntimeError:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
