"""Coverage reporting and data-quality checks for the collected database.

    python -m app.collector status
    python -m app.collector check [--long-days 730]

Example rows show jail IDs, arrest numbers and dates only (no PIDs), so the
output can be pasted into an issue.
"""
from datetime import date, datetime, timedelta, timezone

from . import db

def _today():
    from .collector import LOCAL_TZ
    return datetime.now(LOCAL_TZ).date()


def _one(conn, sql, *args):
    return conn.execute(sql, args).fetchone()[0]


# ---------- status ----------

def status(conn, today: date = None):
    from .collector import RETENTION_DAYS
    today = today or _today()
    days = [r[0] for r in conn.execute("SELECT day FROM collected_days ORDER BY day")]
    first, last = (days[0], days[-1]) if days else (None, None)
    gaps = 0
    if days:
        span = (date.fromisoformat(last) - date.fromisoformat(first)).days + 1
        gaps = span - len(days)
    window_start = (today - timedelta(days=RETENTION_DAYS)).isoformat()
    in_window = sum(1 for d in days if window_start <= d < today.isoformat())

    runs = [dict(r) for r in conn.execute(
        "SELECT id, kind, started_at, finished_at, requests, stop_reason, error, days "
        "FROM runs ORDER BY id DESC LIMIT 5")]
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    return {
        "schema_version": db.schema_version(conn),
        "days": {
            "collected": len(days), "earliest": first, "latest": last,
            "gaps_between": gaps,
            "with_errors": _one(conn, "SELECT COUNT(*) FROM collected_days WHERE errors > 0"),
            "with_zero_arrests": _one(conn, "SELECT COUNT(*) FROM collected_days WHERE arrests = 0"),
            "retention_window": RETENTION_DAYS, "in_window": in_window,
            "remaining_in_window": RETENTION_DAYS - in_window,
        },
        "records": {
            "arrests": _one(conn, "SELECT COUNT(*) FROM arrests"),
            "charges": _one(conn, "SELECT COUNT(*) FROM charges"),
            "people": _one(conn, "SELECT COUNT(*) FROM (SELECT pid FROM arrests UNION "
                                 "SELECT pid FROM stays)"),
            "people_with_stay_history": _one(
                conn, "SELECT COUNT(*) FROM people WHERE stays_fetched_at IS NOT NULL"),
            "stays": _one(conn, "SELECT COUNT(*) FROM stays"),
            "open_stays": _one(conn, "SELECT COUNT(*) FROM stays "
                                     "WHERE is_active = 1 OR released_at IS NULL"),
            "earliest_booking": _one(conn, "SELECT MIN(committed_at) FROM stays"),
            "latest_booking": _one(conn, "SELECT MAX(committed_at) FROM stays"),
        },
        "runs": runs,
        "errors": {
            "total": _one(conn, "SELECT COUNT(*) FROM crawl_errors"),
            "last_24h": _one(conn, "SELECT COUNT(*) FROM crawl_errors WHERE at >= ?", since),
            "by_kind": {r[0]: r[1] for r in conn.execute(
                "SELECT kind, COUNT(*) FROM crawl_errors GROUP BY kind ORDER BY 2 DESC")},
            "latest": [dict(r) for r in conn.execute(
                "SELECT at, day, kind, item, error FROM crawl_errors ORDER BY id DESC LIMIT 3")],
        },
    }


def format_status(s):
    d, r, e = s["days"], s["records"], s["errors"]
    lines = [
        f"Schema version   {s['schema_version']}",
        "",
        "Days",
        f"  collected      {d['collected']:,}  ({d['earliest'] or '-'} to {d['latest'] or '-'})",
        f"  gaps           {d['gaps_between']:,} uncollected days inside that range",
        f"  3-year window  {d['in_window']:,} of {d['retention_window']:,} collected, "
        f"{d['remaining_in_window']:,} to go",
        f"  with errors    {d['with_errors']:,}   (re-run with backfill --retry-errors)",
        f"  zero arrests   {d['with_zero_arrests']:,}",
        "",
        "Records",
        f"  arrests        {r['arrests']:,}  ({r['charges']:,} charges)",
        f"  people         {r['people']:,}  ({r['people_with_stay_history']:,} with full stay history)",
        f"  stays          {r['stays']:,}  ({r['open_stays']:,} open)",
        f"  bookings       {r['earliest_booking'] or '-'} to {r['latest_booking'] or '-'}",
        "",
        "Recent runs",
    ]
    if not s["runs"]:
        lines.append("  (none)")
    for run in s["runs"]:
        state = run["stop_reason"] or ("running or killed" if not run["finished_at"] else "?")
        lines.append(f"  #{run['id']:<4} {run['kind'] or '-':<8} {run['started_at']}  "
                     f"{run['requests'] or 0:>6,} req  {state}"
                     + (f"  ERROR {run['error']}" if run["error"] else ""))
    lines += ["", "Errors",
              f"  total          {e['total']:,} ({e['last_24h']:,} in the last 24h)"]
    if e["by_kind"]:
        lines.append("  by kind        " + ", ".join(f"{k} {v:,}" for k, v in e["by_kind"].items()))
    for err in e["latest"]:
        lines.append(f"  {err['at']} {err['kind']} {err['item'] or ''} {err['error'][:100]}")
    return "\n".join(lines)


# ---------- data-quality checks ----------

# Columns that must never exist: personal data the project does not keep.
# Matched against the underscore-separated words of each column name.
FORBIDDEN_WORDS = {"name", "firstname", "lastname", "first", "last", "middle", "dob", "birth",
                   "birthdate", "address", "street", "image", "imageurl", "mugshot", "photo",
                   "ssn"}


def checks(conn, long_days: int = 730, examples: int = 5, now: datetime = None):
    """Run every check. Each result: name, severity (error/warn/info), count,
    what it means, and a few example rows."""
    now = now or datetime.now(timezone.utc)
    now_s = now.isoformat(timespec="minutes")
    soon = (now + timedelta(days=1)).isoformat(timespec="minutes")
    long_ago = (now - timedelta(days=long_days)).isoformat(timespec="minutes")
    out = []

    def check(name, severity, meaning, count_sql, example_sql=None, args=()):
        count = conn.execute(count_sql, args).fetchone()[0]
        ex = []
        if count and example_sql:
            ex = [dict(r) for r in conn.execute(example_sql + f" LIMIT {int(examples)}", args)]
        out.append({"name": name, "severity": severity, "count": count,
                    "meaning": meaning, "examples": ex})

    # --- privacy ---
    bad = []
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                 "AND name NOT LIKE 'sqlite_%'"):
        for col in conn.execute(f"PRAGMA table_info({table})"):
            if FORBIDDEN_WORDS & set(col["name"].lower().split("_")):
                bad.append({"table": table, "column": col["name"]})
    out.append({"name": "personal_data_columns", "severity": "error", "count": len(bad),
                "meaning": "columns that look like names, DOBs, addresses or images",
                "examples": bad[:examples]})

    # --- stays ---
    check("release_before_booking", "error",
          "released_at earlier than committed_at",
          "SELECT COUNT(*) FROM stays WHERE released_at < committed_at",
          "SELECT jid, committed_at, released_at FROM stays WHERE released_at < committed_at")
    check("future_timestamps", "error",
          "booking or release more than a day in the future",
          "SELECT COUNT(*) FROM stays WHERE committed_at > ? OR released_at > ?",
          "SELECT jid, committed_at, released_at FROM stays "
          "WHERE committed_at > ? OR released_at > ?", (soon, soon))
    check("stay_without_booking_time", "warn",
          "stay summary had no Committed/TimeIn",
          "SELECT COUNT(*) FROM stays WHERE committed_at IS NULL",
          "SELECT jid, arrest_num, fetched_at FROM stays WHERE committed_at IS NULL")
    check("duplicate_bookings", "warn",
          "same person, same booking time, different jail IDs",
          "SELECT COUNT(*) FROM (SELECT 1 FROM stays WHERE committed_at IS NOT NULL "
          "GROUP BY pid, committed_at HAVING COUNT(*) > 1)",
          "SELECT committed_at, GROUP_CONCAT(jid) AS jids FROM stays "
          "WHERE committed_at IS NOT NULL GROUP BY pid, committed_at HAVING COUNT(*) > 1")
    check("arrest_on_several_stays", "info",
          "one arrest number linked to more than one stay (re-commitments, transfers)",
          "SELECT COUNT(*) FROM (SELECT 1 FROM stays WHERE arrest_num IS NOT NULL "
          "GROUP BY arrest_num HAVING COUNT(*) > 1)",
          "SELECT arrest_num, GROUP_CONCAT(jid) AS jids FROM stays WHERE arrest_num IS NOT NULL "
          "GROUP BY arrest_num HAVING COUNT(*) > 1")
    check("long_closed_stays", "warn",
          f"released stays longer than {long_days} days",
          "SELECT COUNT(*) FROM stays WHERE released_at IS NOT NULL "
          "AND julianday(released_at) - julianday(committed_at) > ?",
          "SELECT jid, committed_at, released_at, status FROM stays WHERE released_at IS NOT NULL "
          "AND julianday(released_at) - julianday(committed_at) > ? "
          "ORDER BY julianday(released_at) - julianday(committed_at) DESC", (long_days,))
    check("long_open_stays", "warn",
          f"stays still open after {long_days} days (check they really are in custody)",
          "SELECT COUNT(*) FROM stays WHERE released_at IS NULL AND committed_at < ?",
          "SELECT jid, committed_at, status, is_active FROM stays "
          "WHERE released_at IS NULL AND committed_at < ? ORDER BY committed_at", (long_ago,))
    check("inactive_without_release", "warn",
          "listed as not active, but the summary had no release time",
          "SELECT COUNT(*) FROM stays WHERE is_active = 0 AND released_at IS NULL",
          "SELECT jid, committed_at, status FROM stays WHERE is_active = 0 AND released_at IS NULL")
    check("open_stay_vanished", "warn",
          "open stay missing from the person's latest stay list (expunged or re-keyed?)",
          "SELECT COUNT(*) FROM stays s JOIN people p ON p.pid = s.pid "
          "WHERE s.released_at IS NULL AND s.seen_at < p.stays_fetched_at",
          "SELECT s.jid, s.committed_at, s.seen_at FROM stays s JOIN people p ON p.pid = s.pid "
          "WHERE s.released_at IS NULL AND s.seen_at < p.stays_fetched_at")
    check("implausible_age", "warn",
          "age at booking under 10 or over 100",
          "SELECT COUNT(*) FROM stays WHERE age < 10 OR age > 100",
          "SELECT jid, committed_at, age FROM stays WHERE age < 10 OR age > 100")

    # --- arrests ---
    # Only count arrests whose person was fetched well after the arrest; others
    # may simply not have been looked up yet.
    covered = ("FROM arrests a JOIN people p ON p.pid = a.pid "
               "WHERE date(p.stays_fetched_at) >= date(a.arrest_date, '+2 days') "
               "AND NOT EXISTS (SELECT 1 FROM stays s WHERE s.arrest_num = a.arrest_num)")
    check("arrest_without_stay", "info",
          "arrest with no jail stay (citations, releases at the magistrate, "
          "stays filed under another arrest number)",
          "SELECT COUNT(*) " + covered,
          "SELECT a.arrest_num, a.arrest_date " + covered + " ORDER BY a.arrest_date DESC")
    check("arrest_pid_mismatch", "error",
          "arrest and its stay belong to different PIDs",
          "SELECT COUNT(*) FROM arrests a JOIN stays s ON s.arrest_num = a.arrest_num "
          "WHERE s.pid <> a.pid",
          "SELECT a.arrest_num, s.jid FROM arrests a JOIN stays s ON s.arrest_num = a.arrest_num "
          "WHERE s.pid <> a.pid")
    check("arrest_without_charges", "warn",
          "arrest stored with no charges",
          "SELECT COUNT(*) FROM arrests a WHERE NOT EXISTS "
          "(SELECT 1 FROM charges c WHERE c.arrest_num = a.arrest_num)",
          "SELECT arrest_num, arrest_date FROM arrests a WHERE NOT EXISTS "
          "(SELECT 1 FROM charges c WHERE c.arrest_num = a.arrest_num) ORDER BY arrest_date DESC")
    check("charge_without_class", "info",
          "charges with no ArrestType (classified as order/process only)",
          "SELECT COUNT(*) FROM charges WHERE charge_class IS NULL",
          "SELECT arrest_num, seq, description FROM charges WHERE charge_class IS NULL")

    # --- coverage ---
    check("days_with_zero_arrests", "warn",
          "collected days with no arrests (outage, or the search failed silently?)",
          "SELECT COUNT(*) FROM collected_days WHERE arrests = 0",
          "SELECT day, collected_at FROM collected_days WHERE arrests = 0 ORDER BY day")
    check("days_with_errors", "warn",
          "collected days where some items failed (backfill --retry-errors)",
          "SELECT COUNT(*) FROM collected_days WHERE errors > 0",
          "SELECT day, errors FROM collected_days WHERE errors > 0 ORDER BY day")
    check("unfinished_runs", "info",
          "runs with no finish time (killed, or running now)",
          "SELECT COUNT(*) FROM runs WHERE finished_at IS NULL",
          "SELECT id, kind, started_at FROM runs WHERE finished_at IS NULL ORDER BY id DESC")
    return out


def format_checks(results):
    lines = []
    for r in results:
        mark = "ok " if not r["count"] else {"error": "ERR", "warn": "WRN", "info": "inf"}[r["severity"]]
        lines.append(f"[{mark}] {r['name']:<28} {r['count']:>7,}  {r['meaning']}")
        for ex in r["examples"]:
            lines.append("        " + "  ".join(f"{k}={v}" for k, v in ex.items()))
    return "\n".join(lines)
