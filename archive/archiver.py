"""Private archive of Mecklenburg County Sheriff arrest records.

Pulls every arrest by date from the Sheriff's public Arrest Inquiry, plus
details, charges, the booking photo, and every jail stay (with charges and
sentences) for each person. Stores it all in SQLite (store.py) and photos on disk.
"""
import hashlib
import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import store

BASE = "https://mecksheriffweb.mecklenburgcountync.gov"
DELAY = float(os.environ.get("REQUEST_DELAY", "0.5"))
USER_AGENT = os.environ.get("USER_AGENT", "Mozilla/5.0 (compatible; personal-archive)")
LOCAL_TZ = ZoneInfo("America/New_York")
PAGE = 100
RETENTION_DAYS = 3 * 365          # the Sheriff keeps about 3 years online
RECENT_DAYS = 3                   # days re-pulled in full each night (late updates)
HISTORY_REFRESH_DAYS = 7          # re-pull a person's stays at most this often
# When an arrest disappears from the Sheriff's site well inside the 3-year
# window, it was most likely expunged. By default the archive deletes it too.
PURGE_REMOVED = os.environ.get("PURGE_REMOVED", "1") == "1"
# Expunctions trickle in a few at a time. If more than this share of a day's
# arrests vanish in one check, treat it as a site glitch and delete nothing.
VERIFY_MAX_MISSING = float(os.environ.get("VERIFY_MAX_MISSING", "0.25"))

log = logging.getLogger("archive")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def today_local():
    return datetime.now(LOCAL_TZ).date()


class Client:
    def __init__(self, delay=DELAY):
        self.delay, self.requests, self._last = delay, 0, 0.0

    def _wait(self):
        pause = self._last + self.delay - time.monotonic()
        if pause > 0:
            time.sleep(pause)

    def fetch(self, url, accept_json=True, tries=4):
        last_exc = None
        for attempt in range(tries):
            self._wait()
            req = urllib.request.Request(url, headers={
                "User-Agent": USER_AGENT, "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json" if accept_json else "image/*"})
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    body, ctype = resp.read(), resp.headers.get("Content-Type", "")
                self.requests += 1
                self._last = time.monotonic()
                return (json.loads(body) if accept_json else (body, ctype))
            except Exception as exc:
                self._last = time.monotonic()
                last_exc = exc
                if attempt < tries - 1:
                    time.sleep(2 ** (attempt + 1))
        raise last_exc

    def api(self, path, **params):
        return self.fetch(f"{BASE}{path}?{urllib.parse.urlencode(params)}")


# ---------- parsing ----------

_DOTNET = re.compile(r"/Date\((-?\d+)")


def dotnet(value):
    m = _DOTNET.search(str(value or ""))
    if not m or int(m.group(1)) <= 0:
        return None
    return datetime.fromtimestamp(int(m.group(1)) / 1000, tz=timezone.utc)


def iso_utc(dt):
    return dt.isoformat(timespec="seconds") if dt else None


def iso_local_date(dt):
    return dt.astimezone(LOCAL_TZ).date().isoformat() if dt else None


def mdy(value):
    try:
        return datetime.strptime(str(value).strip(), "%m/%d/%Y").date().isoformat()
    except ValueError:
        return None


def clean(v):
    if v is None:
        return None
    v = re.sub(r"\s+", " ", str(v)).strip()
    return v or None


def dumps(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


# ---------- archiving ----------

def search_day(client, day):
    rows, page = [], 1
    while True:
        data = client.api("/Arrest/_Search", lastName="", firstName="", pid="", arrestNum="",
                          arrestDate=day.strftime("%m/%d/%Y"), last24="false",
                          max=PAGE, page=page) or []
        rows.extend(data)
        total = int(data[0].get("TotalRows") or 0) if data else 0
        if not data or page * PAGE >= total:
            return rows
        page += 1


def upsert_person(conn, pid, src):
    """Keep the latest identifying details for a person."""
    now = now_iso()
    vals = dict(
        first_name=clean(src.get("FirstName")), middle_name=clean(src.get("MiddleName")),
        last_name=clean(src.get("LastName")), full_name=clean(src.get("Name")),
        alias=clean(src.get("Alias")), dob=iso_local_date(dotnet(src.get("DOB"))),
        race=clean(src.get("Race")), ethnicity=clean(src.get("Ethnicity")), sex=clean(src.get("Sex")),
        height=clean(src.get("Height") or (
            f"{src.get('HeightFeet')}'{src.get('HeightInches')}" if src.get("HeightFeet") else None)),
        weight=clean(src.get("Weight")), address=clean(src.get("Address")),
        address2=clean(src.get("Address2")),
    )
    exists = conn.execute("SELECT 1 FROM people WHERE pid=?", (pid,)).fetchone()
    if exists:
        sets = ", ".join(f"{k}=COALESCE(?, {k})" for k in vals)
        conn.execute(f"UPDATE people SET {sets}, last_seen=? WHERE pid=?",
                     (*vals.values(), now, pid))
    else:
        conn.execute(
            f"INSERT INTO people (pid, {', '.join(vals)}, first_seen, last_seen) "
            f"VALUES (?, {', '.join('?' * len(vals))}, ?, ?)", (pid, *vals.values(), now, now))


def archive_arrest(conn, client, row, day, refresh):
    arrest_num, pid = row["ArrestNumber"], int(row["PID"])
    existing = conn.execute("SELECT 1 FROM arrests WHERE arrest_num=?", (arrest_num,)).fetchone()
    now = now_iso()
    if existing and not refresh:
        conn.execute("UPDATE arrests SET last_seen=? WHERE arrest_num=?", (now, arrest_num))
        return False

    det = client.api("/Arrest/_Details", arrestNum=arrest_num, pid=pid) or {}
    charges = client.api("/Arrest/_Charges", arrestNum=arrest_num) or []
    src = {**row, **{k: v for k, v in det.items() if v not in (None, "")}}
    conn.execute("""
        INSERT INTO arrests (arrest_num, pid, arrest_date, arrested_time, arrested_by,
            first_name, middle_name, last_name, full_name, alias, dob, race, ethnicity, sex,
            height_feet, height_inches, weight, address, image_url, mugshot_url,
            search_json, details_json, first_seen, last_seen)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(arrest_num) DO UPDATE SET
            arrested_time=excluded.arrested_time, arrested_by=excluded.arrested_by,
            first_name=excluded.first_name, middle_name=excluded.middle_name,
            last_name=excluded.last_name, full_name=excluded.full_name, alias=excluded.alias,
            dob=excluded.dob, race=excluded.race, ethnicity=excluded.ethnicity, sex=excluded.sex,
            height_feet=excluded.height_feet, height_inches=excluded.height_inches,
            weight=excluded.weight, address=excluded.address, image_url=excluded.image_url,
            mugshot_url=excluded.mugshot_url, search_json=excluded.search_json,
            details_json=excluded.details_json, last_seen=excluded.last_seen
    """, (arrest_num, pid, mdy(row.get("ArrestedDate")) or day.isoformat(),
          clean(det.get("ArrestedTime")), clean(det.get("ArrestedBy")),
          clean(row.get("FirstName")), clean(row.get("MiddleName")), clean(row.get("LastName")),
          clean(det.get("Name")), clean(det.get("Alias")),
          iso_local_date(dotnet(row.get("DOB") or det.get("DOB"))),
          clean(src.get("Race")), clean(src.get("Ethnicity")), clean(src.get("Sex")),
          clean(det.get("HeightFeet")), clean(det.get("HeightInches")), clean(det.get("Weight")),
          clean(det.get("Address")), src.get("ImageUrl"), src.get("MugshotImageUrl"),
          dumps(row), dumps(det), now, now))
    conn.execute("DELETE FROM arrest_charges WHERE arrest_num=?", (arrest_num,))
    for i, c in enumerate(charges):
        conn.execute("INSERT OR REPLACE INTO arrest_charges VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            arrest_num, int(c.get("SequenceNum") or i), clean(c.get("Description")),
            clean(c.get("ArrestType")), clean(c.get("Process")), clean(c.get("BondType")),
            clean(c.get("BondAmount")), clean(c.get("CaseNumber")),
            clean(c.get("MagistrateInitials")), clean(c.get("RecordId")), dumps(c)))
    upsert_person(conn, pid, src)
    save_photo(conn, client, arrest_num, pid, src)
    conn.commit()
    return True


def save_photo(conn, client, arrest_num, pid, src):
    if conn.execute("SELECT 1 FROM photos WHERE arrest_num=?", (arrest_num,)).fetchone():
        return
    candidates = []
    for key in ("ImageUrl", "MugshotImageUrl"):
        url = src.get(key)
        if url:
            candidates += [url.replace("http://", "https://", 1), url]
    for url in dict.fromkeys(candidates):
        try:
            body, ctype = client.fetch(url, accept_json=False, tries=2)
        except Exception:
            continue
        if not body or not ctype.startswith("image/"):
            continue
        ext = {"image/png": "png", "image/gif": "gif", "image/bmp": "bmp"}.get(ctype.split(";")[0], "jpg")
        rel = f"photos/{str(pid)[-2:].zfill(2)}/{pid}/{arrest_num}.{ext}"
        path = store.DATA_DIR / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        conn.execute("INSERT OR REPLACE INTO photos VALUES (?,?,?,?,?,?,?,?)", (
            arrest_num, pid, rel, hashlib.sha256(body).hexdigest(), len(body), ctype, url, now_iso()))
        return
    log.warning("no photo for arrest %s", arrest_num)


def archive_person_history(conn, client, pid, force=False):
    """All jail stays for a person (3-year window) with charges and sentences.
    Closed stays are fetched once; open ones are refreshed."""
    row = conn.execute("SELECT history_fetched_at FROM people WHERE pid=?", (pid,)).fetchone()
    if row and row["history_fetched_at"] and not force:
        fetched = datetime.fromisoformat(row["history_fetched_at"])
        if datetime.now(timezone.utc) - fetched < timedelta(days=HISTORY_REFRESH_DAYS):
            return
    stays = client.api("/Inmate/_Search", pid=pid, jid="", activeOnly="false", firstName="",
                       lastName="", prisType="", max=PAGE, page=1) or []
    for s in stays:
        jid = s.get("JID")
        if not jid:
            continue
        active = (s.get("IsActive") or "").upper() == "Y"
        known = conn.execute("SELECT released_at FROM stays WHERE jid=?", (jid,)).fetchone()
        if known and known["released_at"] and not active:
            continue
        summ = client.api("/Inmate/_Summary", pid=pid, jid=jid) or {}
        released = None if active else dotnet(summ.get("Released") or summ.get("TimeOut"))
        conn.execute("""INSERT OR REPLACE INTO stays VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
            jid, pid, clean(s.get("ArrestNumber") or summ.get("ArrestNumber")), clean(summ.get("OBID")),
            iso_utc(dotnet(summ.get("Committed") or summ.get("TimeIn"))), iso_utc(released),
            1 if active else 0, clean(summ.get("ImprisonmentStatus")), clean(summ.get("Housing")),
            clean(summ.get("ByField")), clean(summ.get("Name")), clean(summ.get("Alias")),
            clean(summ.get("Address")), clean(summ.get("Address2")), dumps(summ), dumps(s), now_iso()))
        if summ.get("OBID"):
            try:
                charges = client.api("/Inmate/_GetCharges", obid=summ["OBID"]) or []
            except Exception as exc:
                log.warning("stay charges failed for %s: %s", jid, exc)
                charges = []
            conn.execute("DELETE FROM stay_charges WHERE jid=?", (jid,))
            for i, c in enumerate(charges):
                conn.execute("INSERT INTO stay_charges VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                    jid, i, clean(c.get("Reference")), clean(c.get("OffenseCode")),
                    clean(c.get("Description")), clean(c.get("DISP")),
                    clean(c.get("ActualBailAmount")), clean(c.get("County")), clean(c.get("Court")),
                    clean(c.get("CourtDate")), clean(c.get("CaseNumber")),
                    clean(c.get("OrderType")), clean(c.get("OFA")), dumps(c)))
        try:
            sentences = client.api("/Inmate/_GetSentences", pid=pid, jid=jid) or []
        except Exception as exc:
            log.warning("sentences failed for %s: %s", jid, exc)
            sentences = []
        conn.execute("DELETE FROM stay_sentences WHERE jid=?", (jid,))
        for i, c in enumerate(sentences):
            conn.execute("INSERT INTO stay_sentences VALUES (?,?,?,?,?,?)", (
                jid, i, clean(c.get("StartDateFormatted")), clean(c.get("EndDateFormatted")),
                clean(c.get("EndDate2formatted")), dumps(c)))
        upsert_person(conn, pid, summ)
        conn.commit()
    conn.execute("UPDATE people SET history_fetched_at=? WHERE pid=?", (now_iso(), pid))
    conn.commit()


class DayFailed(Exception):
    """Too many items failed for a day to count as archived (site trouble)."""


def archive_day(conn, client, day, refresh=False):
    """Archive one arrest date. refresh=True re-pulls arrests already stored.

    A single arrest or person that keeps failing is logged in `failed_items`
    and retried by the nightly job, instead of blocking the backfill on this
    day forever. If most items fail, the site is probably down: the day is
    not marked done and DayFailed is raised."""
    rows = search_day(client, day)  # a failed search raises: day not marked
    arrests = {r["ArrestNumber"]: r for r in rows if r.get("ArrestNumber") and r.get("PID")}
    failures, attempts = [], 0

    def attempt(kind, item, fn):
        nonlocal attempts
        attempts += 1
        try:
            fn()
        except Exception as exc:
            conn.rollback()
            failures.append((kind, str(item), repr(exc)[:500]))
            log.warning("%s %s failed on %s: %s", kind, item, day, exc)

    for row in arrests.values():
        attempt("arrest", row["ArrestNumber"],
                lambda row=row: archive_arrest(conn, client, row, day, refresh))
    for pid in {int(r["PID"]) for r in arrests.values()}:
        has_new = conn.execute(
            "SELECT 1 FROM arrests a WHERE a.pid=? AND a.arrest_date=? AND NOT EXISTS "
            "(SELECT 1 FROM stays s WHERE s.arrest_num=a.arrest_num)", (pid, day.isoformat())).fetchone()
        attempt("person", pid, lambda pid=pid, force=bool(has_new) or refresh:
                archive_person_history(conn, client, pid, force=force))

    if failures and len(failures) * 2 > attempts:
        raise DayFailed(f"{day}: {len(failures)} of {attempts} items failed; not marking done")
    conn.execute("DELETE FROM failed_items WHERE day=?", (day.isoformat(),))
    conn.executemany("INSERT INTO failed_items (day, kind, item, error, at) VALUES (?,?,?,?,?)",
                     [(day.isoformat(), k, i, e, now_iso()) for k, i, e in failures])
    conn.execute("INSERT OR REPLACE INTO days (day, arrests, collected_at, verified_at) "
                 "VALUES (?,?,?,COALESCE((SELECT verified_at FROM days WHERE day=?), NULL))",
                 (day.isoformat(), len(arrests), now_iso(), day.isoformat()))
    conn.commit()
    log.info("%s: %d arrests archived, %d failed items (%d requests total)", day, len(arrests),
             len(failures), client.requests)
    return len(arrests)


def retry_failed_days(conn, client, limit=20):
    """Re-run days that had failed items. Stored arrests are skipped, so only
    what's missing is fetched again."""
    days = [date.fromisoformat(r[0]) for r in conn.execute(
        "SELECT DISTINCT day FROM failed_items ORDER BY day DESC LIMIT ?", (limit,))]
    for d in days:
        try:
            archive_day(conn, client, d)
        except DayFailed as exc:
            log.warning("retry: %s", exc)
    return len(days)


def refresh_open_stays(conn, client):
    pids = [r[0] for r in conn.execute("SELECT DISTINCT pid FROM stays WHERE is_active=1")]
    for pid in pids:
        archive_person_history(conn, client, pid, force=True)
    log.info("refreshed %d people still in custody", len(pids))


def verify_day(conn, client, day):
    """Re-search an archived day. Arrests that vanished from the Sheriff's site
    inside the retention window were most likely expunged and are purged.

    Guard against site glitches deleting good data: if the search comes back
    empty, or more than VERIFY_MAX_MISSING of the day's arrests are missing at
    once, nothing is deleted and the day is left for the next verify."""
    live = {r["ArrestNumber"] for r in search_day(client, day) if r.get("ArrestNumber")}
    stored = [r["arrest_num"] for r in conn.execute(
        "SELECT arrest_num FROM arrests WHERE arrest_date=?", (day.isoformat(),))]
    missing = [a for a in stored if a not in live]
    aged = (today_local() - day).days > RETENTION_DAYS - 30
    if missing and not aged and (not live or len(missing) > VERIFY_MAX_MISSING * len(stored)):
        log.warning("verify %s: %d of %d arrests missing at once; looks like a site problem, "
                    "not expunctions. Nothing deleted.", day, len(missing), len(stored))
        return 0
    for arrest_num in missing:
        reason = "aged_out" if aged else "expunged_or_removed"
        conn.execute("INSERT INTO removals VALUES (?,?,?,?)", (arrest_num, day.isoformat(), reason, now_iso()))
        if reason == "expunged_or_removed" and PURGE_REMOVED:
            purge_arrest(conn, arrest_num)
    conn.execute("UPDATE days SET verified_at=? WHERE day=?", (now_iso(), day.isoformat()))
    conn.commit()
    return len(missing)


def purge_arrest(conn, arrest_num):
    photo = conn.execute("SELECT path FROM photos WHERE arrest_num=?", (arrest_num,)).fetchone()
    if photo:
        (store.DATA_DIR / photo["path"]).unlink(missing_ok=True)
    jids = [r[0] for r in conn.execute("SELECT jid FROM stays WHERE arrest_num=?", (arrest_num,))]
    for jid in jids:
        conn.execute("DELETE FROM stay_charges WHERE jid=?", (jid,))
        conn.execute("DELETE FROM stay_sentences WHERE jid=?", (jid,))
        conn.execute("DELETE FROM stays WHERE jid=?", (jid,))
    for table in ("photos", "arrest_charges", "arrests"):
        conn.execute(f"DELETE FROM {table} WHERE arrest_num=?", (arrest_num,))
    # Drop the person entirely if nothing else references them.
    conn.execute("DELETE FROM people WHERE pid NOT IN (SELECT pid FROM arrests) "
                 "AND pid NOT IN (SELECT pid FROM stays)")


# ---------- jobs ----------

class Budget:
    """Stops long runs after a time or request limit."""

    def __init__(self, client, max_hours=None, max_requests=None):
        self.client, self.start = client, time.monotonic()
        self.max_s = max_hours * 3600 if max_hours else None
        self.max_requests = max_requests

    def spent(self):
        return ((self.max_s and time.monotonic() - self.start >= self.max_s)
                or (self.max_requests and self.client.requests >= self.max_requests))


def _run(kind, fn, client=None):
    conn = store.connect()
    client = client or Client()
    run_id = conn.execute("INSERT INTO runs (kind, started_at) VALUES (?,?)", (kind, now_iso())).lastrowid
    conn.commit()
    error, days = None, 0
    try:
        days = fn(conn, client)
    except Exception as exc:
        error = repr(exc)
        log.exception("%s failed", kind)
    conn.execute("UPDATE runs SET finished_at=?, days_done=?, requests=?, error=? WHERE id=?",
                 (now_iso(), days or 0, client.requests, error, run_id))
    conn.commit()
    conn.close()
    if error:
        raise RuntimeError(error)
    return days


def daily():
    """End-of-day job: today plus the last few days in full, then open stays."""
    def job(conn, client):
        t = today_local()
        days = [t - timedelta(days=i) for i in range(RECENT_DAYS - 1, -1, -1)]
        for d in days:
            archive_day(conn, client, d, refresh=True)
        refresh_open_stays(conn, client)
        retry_failed_days(conn, client)
        return len(days)
    return _run("daily", job)


def next_backfill_day(conn):
    """Newest day inside the 3-year window that hasn't been archived yet."""
    done = {r[0] for r in conn.execute("SELECT day FROM days")}
    t = today_local()
    for i in range(1, RETENTION_DAYS + 1):
        d = t - timedelta(days=i)
        if d.isoformat() not in done:
            return d
    return None


def backfill(max_hours=None, max_requests=None, max_days=None):
    """Works backward from yesterday to 3 years ago. Resumable: any day already
    in `days` is skipped, so it can be stopped and restarted at any time."""
    def job(conn, client):
        budget, n = Budget(client, max_hours, max_requests), 0
        while not budget.spent() and (max_days is None or n < max_days):
            d = next_backfill_day(conn)
            if d is None:
                log.info("backfill complete: all days in the 3-year window archived")
                break
            archive_day(conn, client, d)
            n += 1
        return n
    return _run("backfill", job)


def verify(max_days=None):
    """Re-checks archived days, oldest verification first."""
    def job(conn, client):
        days = [date.fromisoformat(r[0]) for r in conn.execute(
            "SELECT day FROM days ORDER BY COALESCE(verified_at, '') , day LIMIT ?",
            (max_days or -1,))]
        removed = sum(verify_day(conn, client, d) for d in days)
        log.info("verified %d days, %d arrests no longer on the Sheriff's site", len(days), removed)
        return len(days)
    return _run("verify", job)


def status():
    conn = store.connect()
    q = lambda sql: conn.execute(sql).fetchone()[0]
    out = {
        "days_archived": q("SELECT COUNT(*) FROM days"),
        "earliest_day": q("SELECT MIN(day) FROM days"),
        "latest_day": q("SELECT MAX(day) FROM days"),
        "days_remaining_in_3yr_window": RETENTION_DAYS - q(
            f"SELECT COUNT(*) FROM days WHERE day >= date('now','localtime','-{RETENTION_DAYS} days')"),
        "arrests": q("SELECT COUNT(*) FROM arrests"),
        "people": q("SELECT COUNT(*) FROM people"),
        "jail_stays": q("SELECT COUNT(*) FROM stays"),
        "in_custody": q("SELECT COUNT(*) FROM stays WHERE is_active=1"),
        "arrest_charges": q("SELECT COUNT(*) FROM arrest_charges"),
        "photos": q("SELECT COUNT(*) FROM photos"),
        "photo_mb": round((q("SELECT COALESCE(SUM(bytes),0) FROM photos")) / 1e6, 1),
        "arrests_missing_photo": q("SELECT COUNT(*) FROM arrests WHERE arrest_num NOT IN (SELECT arrest_num FROM photos)"),
        "removals_detected": q("SELECT COUNT(*) FROM removals"),
        "failed_items_pending": q("SELECT COUNT(*) FROM failed_items"),
        "last_runs": [dict(r) for r in conn.execute(
            "SELECT kind, started_at, finished_at, days_done, requests, error FROM runs ORDER BY id DESC LIMIT 5")],
    }
    conn.close()
    return out
