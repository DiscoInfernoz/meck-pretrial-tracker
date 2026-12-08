# Mecklenburg County Sheriff (MCSO) public inquiry: API notes

These are internal JSON endpoints behind the public Arrest Inquiry and Inmate
Inquiry at `https://mecksheriffweb.mecklenburgcountync.gov`. They are
undocumented and have no published terms of use. Keep the crawl low-rate (one
request at a time, about 0.5 s apart), and expect the endpoints to change.

All requests are `GET`, need no login, and return JSON when sent
`X-Requested-With: XMLHttpRequest`. The main `www.mecksheriff.com` site is
behind Cloudflare and blocks scripted requests; this subdomain does not.

## Retention

The FAQ says records stay online **3 years** from arrest or release. Expunged
records are removed early, and the data is real-time.

## Identifiers

- **PID**: person ID based on fingerprints. It stays the same across every
  arrest and jail stay, so it is the right key for repeat-booking analysis.
- **JID**: jail ID, one per booking (stay), for example `25-103311`.
- **ArrestNumber**: one per arrest. It links arrests to stays.
- **OBID**: internal ID of a stay, used for inmate charges.

## Endpoints

| Endpoint | Params | Returns |
|---|---|---|
| `/Arrest/_Search` | `lastName, firstName, pid, arrestNum, arrestDate (MM/DD/YYYY), last24, max, page` | Arrest rows. The UI allows only one criterion per search; `arrestDate` alone gives every arrest that day, about 50–100. Fields: `ArrestNumber, PID, ArrestedDate, TotalRows, Page`, plus personal fields. **`JID` is always null here.** Some rows have an empty `ArrestNumber` (in progress?); skip them. Duplicate rows happen; de-duplicate by `ArrestNumber`. |
| `/Arrest/_Charges` | `arrestNum` | Charges: `Description, ArrestType` (e.g. `FELONY - CLASS F`, `MISDEMEANOR`, `TRAFFIC`, sometimes null), `BondType` (SEC, UNS, CASH, CUST, NONE, CONSOL), `BondAmount, CaseNumber, Process, MagistrateInitials` (empty in practice), `SequenceNum` |
| `/Arrest/_Details` | `arrestNum, pid` | Personal details only. `ArrestedBy` (agency) and `ArrestedTime` are **always blank**. Not used. |
| `/Arrest/_GetArrestNumberListByPid` | `pid` | Returned an empty list in testing. |
| `/Inmate/_Search` | `pid, jid, activeOnly, firstName, lastName, prisType, max, page` | One row per jail stay for the person: `JID, ArrestNumber, IsActive (Y/N), TotalRows`. **Cannot search by date.** With `activeOnly=true` and no other criterion it pages through **everyone currently in custody** (about 2,190 in Dec 2026, 22 pages of 100); used to refresh open stays cheaply. |
| `/Inmate/_Summary` | `pid, jid` | `Committed`, `Released`, `TimeIn`, `TimeOut` as `/Date(epoch_ms)/` (true UTC epoch), `ImprisonmentStatus, OBID`, plus personal fields |
| `/Inmate/_GetCharges` | `obid` | Charges on the stay: `Description, DISP` (A active, B bonded, E expired, I inactive), `ActualBailAmount, OrderType, Court, CourtDate, CaseNumber, OffenseCode` |
| `/Inmate/_GetSentences` | (not yet explored) | Sentence details |

Bond and process codes are listed in the site FAQ at `/Inmate/FAQ`.

## Measured costs

Each request takes about 0.15 s. One arrest day is about 1 search + about 60
charge calls + about 60 inmate searches + about 130 summaries, roughly 250
requests. That is about 3 minutes per day at a 0.5 s delay. A full 3-year
backfill (about 1,100 days) is about 55 hours at that rate, so it must be
resumable. Summaries of released stays never change; fetch them once.

Smoke test, 1 Dec 2026, empty database: 86 arrests, 85 people, 210 stays in
their 3-year histories; 382 requests in 4 min 24 s (about 0.69 s per request
including the delay). The first day costs the most, because every person's
whole stay history is new. Later days get cheaper as the same people recur,
since each person's history and each closed stay are fetched only once.
Expect roughly 45 to 55 hours for the whole window.

## Privacy rules for this project

Never store names, addresses, dates of birth, mugshots or image URLs. Store
age at booking, not DOB. Keep PID server-side only. Public output uses
`db.anon_id(pid)`, an HMAC with the secret in `data/anon_salt`.
