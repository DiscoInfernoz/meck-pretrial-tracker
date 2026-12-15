"""De-identified CSV exports of the archive for Tableau, Excel, Power BI,
Google Sheets, LibreOffice and similar tools.

    python -m archive export            # writes ARCHIVE_DIR/exports/*.csv

The scheduler runs this after every nightly pull, so the files are always at
most a day old. They contain NO names, dates of birth, addresses, photos,
arrest numbers, jail IDs or court case numbers (each of those can be looked
up to identify someone). People, arrests and stays get stable random-looking
IDs (an HMAC with the secret in ARCHIVE_DIR/export_salt), so the files join
to each other and stay consistent from night to night.

Tableau Public publishes every workbook openly on the web. These files are
built to be safe for that; the archive database itself is not.
"""
import csv
import hashlib
import hmac
import logging
import os
import secrets
import shutil
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from app.metrics import VIOLENT, bond_for, classify

from . import store
from .archiver import LOCAL_TZ, now_iso

log = logging.getLogger("archive.export")

# Per-arrest and per-stay files, with a one-line description of each column.
# The same text goes into exports/DATA_DICTIONARY.md.
ARREST_COLUMNS = {
    "arrest_id": "Anonymous arrest ID (joins to charges.csv)",
    "person_id": "Anonymous person ID, the same across all of a person's arrests",
    "arrest_date": "Date of arrest (Eastern), YYYY-MM-DD",
    "year": "Year of arrest",
    "month": "First day of the arrest month, for monthly trends",
    "weekday": "Day of the week of the arrest",
    "category": "Most serious category: Violent felony, Other felony, Misdemeanor, "
                "Traffic & infraction, Order / process only",
    "unclassed_charges": "Charges with no class from the Sheriff. If all charges are unclassed, "
                         "the arrest falls into 'Order / process only' even if it was serious",
    "charges": "Number of charges on the arrest",
    "felony_charges": "Charges classed as felonies",
    "bond": "Most restrictive bond type across the charges",
    "total_bond": "Sum of bond amounts in dollars",
    "booked": "1 if the arrest led to a jail booking",
    "booked_at": "Booking time (Eastern), YYYY-MM-DD HH:MM",
    "released_at": "Release time (Eastern); empty if still in custody or never booked",
    "hours_to_release": "Hours from booking to release",
    "in_custody": "1 if still in custody at export time",
    "released_within_24h": "1 if released within 24 hours of booking; empty if booked less than "
                           "24 hours ago",
    "age": "Age at arrest, in years",
    "sex": "Sex as recorded by the Sheriff",
    "race": "Race as recorded by the Sheriff",
    "prior_bookings_3yr": "The person's earlier bookings still in the Sheriff's 3-year window",
    "booked_within_30d_of_release": "1 if this booking began within 30 days of the person's "
                                    "previous release",
}
CHARGE_COLUMNS = {
    "arrest_id": "Anonymous arrest ID (joins to arrests.csv)",
    "seq": "Charge order on the arrest",
    "description": "Charge description as written by the Sheriff",
    "charge_class": "Class as given (e.g. FELONY - CLASS F); empty if not given",
    "level": "Felony, Misdemeanor, Traffic, Infraction, Other, or Unclassed",
    "violent_keyword": "1 if a felony whose description matches the violent-offense keyword list",
    "bond_type": "Bond code (SEC secured, UNS unsecured, CASH, CUST custody release, NONE no "
                 "bond, CONSOL consolidated with another charge, ...)",
    "bond_amount": "Bond amount in dollars",
    "process": "Process type (ORDER FOR ARREST, ...)",
}
STAY_COLUMNS = {
    "stay_id": "Anonymous jail stay ID",
    "person_id": "Anonymous person ID (joins to arrests.csv)",
    "arrest_id": "Anonymous ID of the linked arrest, if that arrest is in the archive",
    "booked_at": "Booking time (Eastern)",
    "released_at": "Release time (Eastern); empty if still in custody",
    "hours_in_custody": "Hours from booking to release (or to export time if still in custody)",
    "in_custody": "1 if still in custody at export time",
    "status": "Imprisonment status text",
}


class Ids:
    """Stable anonymous IDs: an HMAC of the real ID with a secret salt, so
    nobody can rebuild them by hashing every arrest number."""

    def __init__(self, salt: bytes):
        self.salt = salt

    @classmethod
    def load(cls, data_dir):
        path = data_dir / "export_salt"
        if not path.exists():
            data_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(secrets.token_hex(32))
            path.chmod(0o600)
        return cls(bytes.fromhex(path.read_text().strip()))

    def __call__(self, prefix, value):
        if value is None:
            return ""
        digest = hmac.new(self.salt, f"{prefix}:{value}".encode(), hashlib.sha256).hexdigest()
        return f"{prefix.upper()}-{digest[:10].upper()}"


def _dt(s):
    return datetime.fromisoformat(s) if s else None


def _local(dt):
    return dt.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M") if dt else ""


def _money(v):
    try:
        return float(str(v).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None


def _age(dob, on):
    try:
        b = date.fromisoformat(dob)
    except (TypeError, ValueError):
        return ""
    return on.year - b.year - ((on.month, on.day) < (b.month, b.day))


def _level(cls):
    c = (cls or "").upper()
    for key, label in (("FELONY", "Felony"), ("MISDEMEANOR", "Misdemeanor"),
                       ("TRAFFIC", "Traffic"), ("INFRACTION", "Infraction")):
        if c.startswith(key):
            return label
    return "Unclassed" if not c else "Other"


def _flag(b):
    return "" if b is None else int(bool(b))


def build(conn, ids: Ids, now: datetime = None):
    """Returns {'arrests': [...], 'charges': [...], 'stays': [...]} as lists of dicts."""
    now = now or datetime.now(timezone.utc)

    charges = defaultdict(list)
    for c in conn.execute("SELECT * FROM arrest_charges ORDER BY arrest_num, seq"):
        charges[c["arrest_num"]].append({
            "description": c["description"], "charge_class": c["arrest_type"],
            "bond_type": c["bond_type"], "bond_amount": _money(c["bond_amount"]),
            "process": c["process"], "seq": c["seq"]})

    stays_by_pid = defaultdict(list)
    stay_for_arrest = {}
    stay_rows = []
    for s in conn.execute("SELECT jid, pid, arrest_num, committed_at, released_at, is_active, "
                          "imprisonment_status FROM stays ORDER BY committed_at"):
        st = {"jid": s["jid"], "pid": s["pid"], "arrest_num": s["arrest_num"],
              "c": _dt(s["committed_at"]), "r": _dt(s["released_at"]),
              "active": bool(s["is_active"]), "status": s["imprisonment_status"]}
        stay_rows.append(st)
        stays_by_pid[st["pid"]].append(st)
        if st["arrest_num"] and st["arrest_num"] not in stay_for_arrest:
            stay_for_arrest[st["arrest_num"]] = st
    people = {p["pid"]: p for p in conn.execute("SELECT pid, dob, sex, race FROM people")}
    arrest_nums = set()

    arrests = []
    for a in conn.execute("SELECT arrest_num, pid, arrest_date, dob, sex, race FROM arrests "
                          "ORDER BY arrest_date, arrest_num"):
        arrest_nums.add(a["arrest_num"])
        ch = charges.get(a["arrest_num"], [])
        day = date.fromisoformat(a["arrest_date"])
        person = people.get(a["pid"])
        stay = stay_for_arrest.get(a["arrest_num"])
        hours = in_custody = within_24h = prior = rebooked = None
        if stay and stay["c"]:
            in_custody = stay["r"] is None
            if stay["r"]:
                hours = (stay["r"] - stay["c"]).total_seconds() / 3600
            if now - stay["c"] >= timedelta(hours=24):
                within_24h = hours is not None and hours <= 24
            earlier = [s for s in stays_by_pid[a["pid"]] if s["c"] and s["c"] < stay["c"]]
            prior = len(earlier)
            rebooked = any(s["r"] and timedelta(0) <= stay["c"] - s["r"] <= timedelta(days=30)
                           for s in earlier)
        bonds = [c["bond_amount"] for c in ch if c["bond_amount"] is not None]
        arrests.append({
            "arrest_id": ids("a", a["arrest_num"]),
            "person_id": ids("p", a["pid"]),
            "arrest_date": day.isoformat(),
            "year": day.year,
            "month": day.replace(day=1).isoformat(),
            "weekday": day.strftime("%A"),
            "category": classify(ch),
            "unclassed_charges": sum(1 for c in ch if not c["charge_class"]),
            "charges": len(ch),
            "felony_charges": sum(1 for c in ch if _level(c["charge_class"]) == "Felony"),
            "bond": bond_for(ch),
            "total_bond": round(sum(bonds), 2) if bonds else "",
            "booked": _flag(bool(stay)),
            "booked_at": _local(stay["c"]) if stay else "",
            "released_at": _local(stay["r"]) if stay else "",
            "hours_to_release": round(hours, 2) if hours is not None else "",
            "in_custody": _flag(in_custody),
            "released_within_24h": _flag(within_24h),
            "age": _age(a["dob"] or (person["dob"] if person else None), day),
            "sex": a["sex"] or (person["sex"] if person else "") or "",
            "race": a["race"] or (person["race"] if person else "") or "",
            "prior_bookings_3yr": "" if prior is None else prior,
            "booked_within_30d_of_release": _flag(rebooked),
        })

    charge_rows = []
    for arrest_num, ch in sorted(charges.items()):
        for c in ch:
            level = _level(c["charge_class"])
            charge_rows.append({
                "arrest_id": ids("a", arrest_num), "seq": c["seq"],
                "description": c["description"] or "", "charge_class": c["charge_class"] or "",
                "level": level,
                "violent_keyword": int(level == "Felony"
                                       and bool(VIOLENT.search(c["description"] or ""))),
                "bond_type": c["bond_type"] or "",
                "bond_amount": c["bond_amount"] if c["bond_amount"] is not None else "",
                "process": c["process"] or "",
            })

    stays = []
    for s in stay_rows:
        end = s["r"] or (now if s["c"] and s["r"] is None else None)
        stays.append({
            "stay_id": ids("s", s["jid"]), "person_id": ids("p", s["pid"]),
            "arrest_id": ids("a", s["arrest_num"]) if s["arrest_num"] in arrest_nums else "",
            "booked_at": _local(s["c"]), "released_at": _local(s["r"]),
            "hours_in_custody": round((end - s["c"]).total_seconds() / 3600, 2)
            if s["c"] and end else "",
            "in_custody": int(s["r"] is None), "status": s["status"] or "",
        })
    return {"arrests": arrests, "charges": charge_rows, "stays": stays}


def _dictionary(counts, generated):
    out = [f"# Mecklenburg arrest data: export of {generated}", "",
           "De-identified: no names, dates of birth, addresses, photos, arrest numbers, jail",
           "IDs or case numbers. IDs are anonymous but stable from one export to the next.",
           "An arrest is not a conviction. 'Violent felony' is a keyword match on felony",
           "charge descriptions, not a legal definition.", ""]
    for name, cols in (("arrests.csv", ARREST_COLUMNS), ("charges.csv", CHARGE_COLUMNS),
                       ("stays.csv", STAY_COLUMNS)):
        out += [f"## {name} ({counts[name]:,} rows)", "", "| Column | Meaning |", "|---|---|"]
        out += [f"| {k} | {v} |" for k, v in cols.items()]
        out.append("")
    out += ["## Joining", "",
            "- arrests.csv to charges.csv on `arrest_id` (one arrest, many charges)",
            "- arrests.csv to stays.csv on `person_id` (a person's full 3-year booking history)",
            ""]
    return "\n".join(out)


def export(out_dir=None, conn=None, now=None):
    """Write the CSVs and data dictionary. Files are written to a temporary
    folder first and swapped in, so a tool reading them never sees half a file."""
    own = conn is None
    conn = conn or store.connect()
    out_dir = out_dir or store.DATA_DIR / "exports"
    ids = Ids.load(store.DATA_DIR)
    data = build(conn, ids, now)
    if own:
        conn.close()

    tmp = out_dir.parent / f".{out_dir.name}-tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    counts = {}
    for name, cols in (("arrests", ARREST_COLUMNS), ("charges", CHARGE_COLUMNS),
                       ("stays", STAY_COLUMNS)):
        # utf-8-sig so Excel opens accented characters correctly; Tableau doesn't mind.
        with open(tmp / f"{name}.csv", "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.DictWriter(fh, fieldnames=list(cols))
            w.writeheader()
            w.writerows(data[name])
        counts[f"{name}.csv"] = len(data[name])
    (tmp / "DATA_DICTIONARY.md").write_text(_dictionary(counts, now_iso()))
    out_dir.mkdir(parents=True, exist_ok=True)
    for f in tmp.iterdir():
        os.replace(f, out_dir / f.name)
    tmp.rmdir()
    log.info("export: %s to %s", ", ".join(f"{k} {v:,}" for k, v in counts.items()), out_dir)
    return counts
