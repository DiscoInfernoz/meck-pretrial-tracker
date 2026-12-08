"""An in-memory stand-in for the sheriff's JSON endpoints, used as the
Client's `opener`. All people and records here are synthetic."""
import json
import urllib.parse
from datetime import datetime, timedelta, timezone

from app.collector import HttpError


def dotnet(dt):
    return f"/Date({int(dt.timestamp() * 1000)})/" if dt else None


class FakeSheriff:
    """Holds a small world of arrests and stays and answers the endpoints the
    collector uses. `fail` maps (path, key) -> list of exceptions to raise
    before answering (key is the arrestNum / jid / pid / date being asked)."""

    def __init__(self, page_size=100):
        self.arrests = {}       # 'MM/DD/YYYY' -> [row]
        self.charges = {}       # arrest_num -> [charge]
        self.stays = {}         # pid -> [{'JID','ArrestNumber','IsActive'}]
        self.summaries = {}     # jid -> summary dict
        self.roster_override = None
        self.fail = {}
        self.calls = []         # (path, params)
        self.page_size = page_size

    # -- building the world --
    def add_arrest(self, day, arrest_num, pid, charges):
        self.arrests.setdefault(day.strftime("%m/%d/%Y"), []).append(
            {"ArrestNumber": arrest_num, "PID": pid, "ArrestedDate": day.strftime("%m/%d/%Y"),
             "FirstName": "SYNTHETIC", "LastName": "PERSON"})
        self.charges[arrest_num] = charges

    def add_stay(self, pid, jid, arrest_num, committed, released=None, dob=None,
                 status="RELEASED"):
        active = released is None
        self.stays.setdefault(pid, []).append(
            {"JID": jid, "ArrestNumber": arrest_num, "IsActive": "Y" if active else "N",
             "PID": pid})
        self.summaries[jid] = {
            "Committed": dotnet(committed), "Released": dotnet(released),
            "DOB": dotnet(dob or datetime(1990, 6, 15, 4, tzinfo=timezone.utc)),
            "ImprisonmentStatus": "IN CUSTODY" if active else status,
            "FirstName": "SYNTHETIC", "ArrestNumber": arrest_num,
        }

    def release(self, pid, jid, when):
        for s in self.stays[pid]:
            if s["JID"] == jid:
                s["IsActive"] = "N"
        self.summaries[jid]["Released"] = dotnet(when)
        self.summaries[jid]["ImprisonmentStatus"] = "RELEASED"

    # -- serving --
    def _page(self, rows, params):
        size = int(params.get("max", self.page_size))
        page = int(params.get("page", 1))
        out = [dict(r, TotalRows=len(rows), Page=page)
               for r in rows[(page - 1) * size: page * size]]
        return out

    def __call__(self, url, headers, timeout):
        parsed = urllib.parse.urlparse(url)
        path = parsed.path
        params = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
        self.calls.append((path, params))
        key = (params.get("arrestNum") or params.get("jid") or params.get("pid")
               or params.get("arrestDate") or "")
        queue = self.fail.get((path, key)) or self.fail.get((path, "*"))
        if queue:
            exc = queue.pop(0)
            raise exc
        return json.dumps(self.answer(path, params)).encode()

    def answer(self, path, params):
        if path == "/Arrest/_Search":
            return self._page(self.arrests.get(params["arrestDate"], []), params)
        if path == "/Arrest/_Charges":
            if params["arrestNum"] not in self.charges:
                raise HttpError(404, "Not Found")
            return self.charges[params["arrestNum"]]
        if path == "/Inmate/_Search":
            if params.get("activeOnly") == "true" and not params.get("pid"):
                rows = self.roster_override if self.roster_override is not None else [
                    s for ss in self.stays.values() for s in ss if s["IsActive"] == "Y"]
                return self._page(rows, params)
            return self._page(self.stays.get(int(params["pid"]), []), params)
        if path == "/Inmate/_Summary":
            return self.summaries[params["jid"]]
        raise HttpError(404, path)

    def count(self, path):
        return sum(1 for p, _ in self.calls if p == path)


def charge(desc, cls, bond="SEC", amount="1,000.00", seq=1):
    return {"Description": desc, "ArrestType": cls, "BondType": bond, "BondAmount": amount,
            "Process": "", "CaseNumber": f"26CR{seq:06d}", "MagistrateInitials": "",
            "SequenceNum": seq}


def world(today):
    """Three arrest days ending 8 days before `today`, five people, one of whom
    is arrested twice and is still in custody."""
    s = FakeSheriff()
    d1, d2, d3 = (today - timedelta(days=n) for n in (10, 9, 8))
    utc = timezone.utc

    def at(d, h):
        return datetime(d.year, d.month, d.day, h, tzinfo=utc)

    # Person 101: misdemeanor on d1, released same day; violent felony on d3, in custody.
    s.add_arrest(d1, "A-1", 101, [charge("SIMPLE ASSAULT", "MISDEMEANOR", "UNS", "500")])
    s.add_stay(101, "J-1", "A-1", at(d1, 14), at(d1, 20))
    s.add_arrest(d3, "A-5", 101, [charge("AWDW SERIOUS INJURY", "FELONY - CLASS E", "SEC",
                                         "50,000.00")])
    s.add_stay(101, "J-5", "A-5", at(d3, 15))
    # An old stay of person 101 from before the backfill window.
    s.add_stay(101, "J-0", "A-0", at(d1 - timedelta(days=200), 10),
               at(d1 - timedelta(days=190), 10))
    # Person 102: felony larceny on d1, two charges, released next day.
    s.add_arrest(d1, "A-2", 102, [charge("LARCENY OF MOTOR VEHICLE", "FELONY - CLASS H"),
                                  charge("RESIST OFFICER", "MISDEMEANOR", "UNS", "0", seq=2)])
    s.add_stay(102, "J-2", "A-2", at(d1, 16), at(d2, 18))
    # Person 103: citation only on d2, never booked.
    s.add_arrest(d2, "A-3", 103, [charge("SPEEDING", "TRAFFIC", "NONE", "0")])
    # Person 104: on d2, listed twice in the search (duplicate rows happen).
    s.add_arrest(d2, "A-4", 104, [charge("ROBBERY WITH DANGEROUS WEAPON", "FELONY - CLASS D",
                                         "NONE", "0")])
    s.arrests[d2.strftime("%m/%d/%Y")].append(dict(s.arrests[d2.strftime("%m/%d/%Y")][-1]))
    s.add_stay(104, "J-4", "A-4", at(d2, 3), at(d2, 9))
    # A row with an empty arrest number (in-progress booking) is skipped.
    s.arrests[d3.strftime("%m/%d/%Y")].append(
        {"ArrestNumber": "", "PID": 105, "ArrestedDate": d3.strftime("%m/%d/%Y")})
    return s, [d1, d2, d3]
