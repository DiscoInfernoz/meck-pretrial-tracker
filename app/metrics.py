"""Turns stored records into the aggregate, anonymized summary the dashboard shows."""
import re
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import db

LOCAL_TZ = ZoneInfo("America/New_York")

CATEGORIES = ["Violent felony", "Other felony", "Misdemeanor", "Traffic & infraction",
              "Order / process only"]

# Keyword heuristic over the sheriff's charge descriptions. A charge counts as
# violent only when it is also classed as a felony. Abbreviations seen in the
# data (AWDW, ASLT, ...) are included. This is an approximation, documented on
# the page, not a legal classification.
VIOLENT = re.compile(
    r"MURDER|MANSLAUGHTER|HOMICIDE|ASSAULT|ASLT|AWDW|ROBBERY|KIDNAP|ABDUCT|RAPE|"
    r"SEX(UAL)? OFF|SEXUAL BATTERY|STATUTORY|INDECENT LIB|CHILD ABUSE|STRANGL|"
    r"CARJACK|ARSON|HOME INVASION|DISCHARGE (A )?(FIREARM|WEAPON|BARRELED)|"
    r"SHOOT|STALK|HUMAN TRAFFICK|ATT(EMPT(ED)?)? MURDER|VIOLENT", re.I)

BOND_RANK = {"NONE": 6, "SEC": 5, "CASH": 4, "CUST": 3, "UNS": 2, "WPA": 1, "WP": 1}
BOND_LABEL = {"NONE": "No bond allowed", "SEC": "Secured", "CASH": "Cash only",
              "CUST": "Custody release", "UNS": "Unsecured", "WPA": "Written promise",
              "WP": "Written promise"}
BOND_ORDER = ["Secured", "Unsecured", "Written promise", "Custody release", "Cash only",
              "No bond allowed", "None listed"]


def classify(charges):
    classes = [(c["charge_class"] or "").upper() for c in charges]
    felony = [c for c, k in zip(charges, classes) if k.startswith("FELONY")]
    if felony:
        if any(VIOLENT.search(c["description"] or "") for c in felony):
            return "Violent felony"
        return "Other felony"
    if any(k.startswith("MISDEMEANOR") for k in classes):
        return "Misdemeanor"
    if any(k.startswith(("TRAFFIC", "INFRACTION")) for k in classes):
        return "Traffic & infraction"
    return "Order / process only"


def bond_for(charges):
    best = None
    for c in charges:
        code = (c["bond_type"] or "").upper()
        if code in BOND_RANK and (best is None or BOND_RANK[code] > BOND_RANK[best]):
            best = code
    return BOND_LABEL[best] if best else "None listed"


def _dt(s):
    return datetime.fromisoformat(s) if s else None


def _median(xs):
    return round(statistics.median(xs), 1) if xs else None


def _pct(n, d):
    return round(100 * n / d, 1) if d else None


def summary(days=30):
    conn = db.connect()
    now = datetime.now(timezone.utc)
    today = now.astimezone(LOCAL_TZ).date()

    coverage = conn.execute(
        "SELECT MIN(day) first, MAX(day) last, COUNT(*) n FROM collected_days").fetchone()
    last_run = conn.execute(
        "SELECT finished_at, error FROM runs WHERE finished_at IS NOT NULL "
        "ORDER BY id DESC LIMIT 1").fetchone()

    if days:
        start = (today - timedelta(days=days)).isoformat()
        arrest_rows = conn.execute(
            "SELECT * FROM arrests WHERE arrest_date >= ? ORDER BY arrest_date", (start,)).fetchall()
    else:
        arrest_rows = conn.execute("SELECT * FROM arrests ORDER BY arrest_date").fetchall()

    charges = defaultdict(list)
    for c in conn.execute("SELECT * FROM charges"):
        charges[c["arrest_num"]].append(c)

    stays_by_pid = defaultdict(list)
    stay_by_arrest = {}
    for s in conn.execute("SELECT * FROM stays ORDER BY committed_at"):
        s = dict(s)
        s["c"], s["r"] = _dt(s["committed_at"]), _dt(s["released_at"])
        stays_by_pid[s["pid"]].append(s)
        if s["arrest_num"] and s["arrest_num"] not in stay_by_arrest:
            stay_by_arrest[s["arrest_num"]] = s
    conn.close()

    records = []
    for a in arrest_rows:
        ch = charges.get(a["arrest_num"], [])
        stay = stay_by_arrest.get(a["arrest_num"])
        rec = {
            "arrest_num": a["arrest_num"], "pid": a["pid"], "date": a["arrest_date"],
            "category": classify(ch),
            "bond": bond_for(ch), "charges": ch, "stay": stay, "hours": None,
            "in_custody": False, "eligible_24h": False, "prior_bookings": 0,
            "rebooked_30d": False,
        }
        if stay and stay["c"]:
            if stay["r"]:
                rec["hours"] = (stay["r"] - stay["c"]).total_seconds() / 3600
            else:
                rec["in_custody"] = True
            rec["eligible_24h"] = (now - stay["c"]) >= timedelta(hours=24)
            prior = [s for s in stays_by_pid[a["pid"]] if s["c"] and s["c"] < stay["c"]]
            rec["prior_bookings"] = len(prior)
            rec["rebooked_30d"] = any(
                s["r"] and timedelta(0) <= stay["c"] - s["r"] <= timedelta(days=30)
                for s in prior)
        records.append(rec)

    def hours_of(rs):
        return [r["hours"] for r in rs if r["hours"] is not None]

    def within_24h(rs):
        elig = [r for r in rs if r["eligible_24h"]]
        quick = [r for r in elig if r["hours"] is not None and r["hours"] <= 24]
        return _pct(len(quick), len(elig))

    by_cat = defaultdict(list)
    for r in records:
        by_cat[r["category"]].append(r)
    violent = by_cat.get("Violent felony", [])
    with_stay = [r for r in records if r["stay"]]

    # ---- release time by category ----
    release = []
    for cat in CATEGORIES:
        rs = by_cat.get(cat, [])
        hs = hours_of(rs)
        q = statistics.quantiles(hs, n=4) if len(hs) >= 4 else None
        release.append({
            "category": cat, "arrests": len(rs), "released": len(hs),
            "in_custody": sum(r["in_custody"] for r in rs),
            "median_hours": _median(hs),
            "p25_hours": round(q[0], 1) if q else None,
            "p75_hours": round(q[2], 1) if q else None,
            "pct_released_24h": within_24h(rs),
        })

    # ---- bond mix by category ----
    bond_mix = []
    for cat in CATEGORIES:
        cnt = Counter(r["bond"] for r in by_cat.get(cat, []))
        bond_mix.append({"category": cat, "counts": {b: cnt.get(b, 0) for b in BOND_ORDER}})

    # ---- daily volume ----
    daily_counts = Counter(r["date"] for r in records)
    daily_violent = Counter(r["date"] for r in violent)
    collected = {r for r in daily_counts}
    daily = [{"date": d, "arrests": daily_counts[d], "violent_felony": daily_violent[d]}
             for d in sorted(collected)]

    # ---- top charges ----
    charge_stats = defaultdict(lambda: {"count": 0, "felony": 0, "hours": []})
    for r in records:
        for c in r["charges"]:
            desc = re.sub(r"\s+", " ", (c["description"] or "")).strip()
            if not desc:
                continue
            st = charge_stats[desc]
            st["count"] += 1
            st["felony"] += (c["charge_class"] or "").upper().startswith("FELONY")
            if r["hours"] is not None:
                st["hours"].append(r["hours"])
    top_charges = sorted(
        ({"description": k, "count": v["count"], "felony_pct": _pct(v["felony"], v["count"]),
          "median_hours": _median(v["hours"])} for k, v in charge_stats.items()),
        key=lambda x: -x["count"])[:15]

    # ---- prior bookings per arrest (3-year record) ----
    buckets = [("None", 0, 0), ("1", 1, 1), ("2–4", 2, 4), ("5–9", 5, 9), ("10–19", 10, 19),
               ("20 or more", 20, 10**6)]
    prior_dist = []
    for label, lo, hi in buckets:
        rs = [r for r in with_stay if lo <= r["prior_bookings"] <= hi]
        prior_dist.append({
            "bucket": label, "arrests": len(rs),
            "violent_felony": sum(r["category"] == "Violent felony" for r in rs),
            "median_hours": _median(hours_of(rs)),
        })

    # ---- repeat bookings (anonymous) ----
    people = defaultdict(list)
    for r in records:
        people[r["pid"]].append(r)
    repeat = []
    for pid, rs in people.items():
        stays = stays_by_pid.get(pid, [])
        all_hours = [(s["r"] - s["c"]).total_seconds() / 3600
                     for s in stays if s["c"] and s["r"]]
        rebook = sum(
            1 for i, s in enumerate(stays) for p in stays[:i]
            if s["c"] and p["r"] and timedelta(0) <= s["c"] - p["r"] <= timedelta(days=30))
        cats = Counter(r["category"] for r in rs)
        latest = max(rs, key=lambda r: r["date"])
        repeat.append({
            "anon_id": db.anon_id(pid), "bookings_3yr": len(stays),
            "arrests_in_window": len(rs), "violent_felony_in_window": cats.get("Violent felony", 0),
            "latest_category": latest["category"], "median_hours": _median(all_hours),
            "rebooked_within_30d": rebook,
        })
    repeat.sort(key=lambda x: (-x["bookings_3yr"], -x["arrests_in_window"]))
    repeat = [r for r in repeat if r["bookings_3yr"] >= 3][:25]

    hours_all = hours_of(records)
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "window": {"days": days, "start": records[0]["date"] if records else None,
                   "end": records[-1]["date"] if records else None},
        "coverage": {"first_day": coverage["first"], "last_day": coverage["last"],
                     "days_collected": coverage["n"],
                     "last_run": last_run["finished_at"] if last_run else None,
                     "last_error": last_run["error"] if last_run else None},
        "kpis": {
            "arrests": len(records),
            "people": len(people),
            "violent_felony_arrests": len(violent),
            "median_hours_all": _median(hours_all),
            "median_hours_violent_felony": _median(hours_of(violent)),
            "pct_violent_felony_released_24h": within_24h(violent),
            "pct_rebooked_30d": _pct(sum(r["rebooked_30d"] for r in with_stay), len(with_stay)),
            "pct_with_prior_booking": _pct(sum(r["prior_bookings"] > 0 for r in with_stay),
                                           len(with_stay)),
            "in_custody": sum(r["in_custody"] for r in records),
        },
        "daily": daily,
        "release_by_category": release,
        "bond_order": BOND_ORDER,
        "bond_mix": bond_mix,
        "top_charges": top_charges,
        "prior_bookings": prior_dist,
        "repeat": repeat,
    }
