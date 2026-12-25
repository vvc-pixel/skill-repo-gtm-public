---
name: salesforce-health-outreach-sla
description: Salesforce Health Cloud patient outreach / intake SLA monitor — which patient inquiries, intake requests and referrals haven't been contacted within SLA. Reads intake and referral Cases/Leads (by configurable record type), measures time from creation to first outbound contact (first outbound Task/Event of type Call/Email, outbound email, or first status change off "New"), and surfaces open breaches, at-risk records, uncontacted records sitting unassigned in a queue, late contacts, aging buckets and time-to-first-contact by queue / owner and record type — under a Needs-attention / All-clear banner. Patients appear only as salted pseudonyms. Use whenever the user wants to check patient intake or access-center response times, speed-to-lead for patient inquiries, referrals not yet called, intake queue backlog, first-contact SLA breaches, or a morning patient-access report on a Health Cloud org — even if they don't say "skill" or "SOQL". Also trigger when wiring a daily outreach-SLA check into a scheduled /loop or cron run.
---

# Salesforce Health Cloud Patient Outreach SLA (intake first contact)

Who's **waiting for a call back**. Reads intake / referral Cases and Leads
created in the last `--days` and measures how long each waited for its first
outbound contact, against `--sla-hours`. Built on the same approach as
`salesforce-support-sla-monitor` (queue = `00G` owner prefix, wall-clock age
from `CreatedDate`, 200-id `IN` chunks).

- **`scripts/outreach.py` does the deterministic part** — select intake records
  by record type, find each one's first outbound contact across every source,
  classify on-time / late / open breach / at risk, bucket and roll up by queue,
  owner and record type, with every select list checked by the PHI guard.
- **You (Claude) do the read** — lead with open breaches (people still waiting),
  then queue-owned ones nobody has picked up, and say whether a breach pattern
  is one queue / owner or across the board. You only see aggregates and
  pseudonyms.

Read-only (describe + SOQL SELECTs). Standard library only. Auth is assumed
connected — it borrows the `sf` CLI's auto-refreshing token, or
`SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` for headless runs.

## What counts as first contact

The earliest of:

| Source | Rule |
|---|---|
| **Task** | `Type` or `TaskSubtype` in `--contact-types` (default Call, Email); `CallType = Inbound` is ignored. Cases link by `WhatId`, Leads by `WhoId`. |
| **Event** | `Type` in `--contact-types`. |
| **Outbound email** (Cases) | `EmailMessage` with `Incoming = false`. |
| **Status change** | `CaseHistory` / `LeadHistory` row moving `Status` off a `--new-statuses` value (needs field history on Status). |

Each source is best-effort: one that isn't queryable is skipped, and the report
lists the sources it actually read.

## What it flags

| Signal | How |
|---|---|
| **Open breach** | No contact yet and older than `--sla-hours`. |
| **At risk** | No contact yet, past `--at-risk-pct` of the SLA. |
| **Unassigned in queue** | No contact yet and still owned by a queue. |
| **Contacted late** | First contact came after the SLA. |
| **Unknown** | Status moved off "new" but no history/activity shows when — reported, not counted as a breach. |
| **Distribution** | Median / p90 time to contact, % within SLA, first-contact channel mix, waiting-by-age buckets, by queue / owner and record type. |

## Default run

```bash
python3 scripts/outreach.py --target-org <alias>
```

## How to present the result

1. **Lead with the banner** — open breaches first (patients still waiting), then
   at-risk ones you can still save, then uncontacted records stuck in a queue.
   Refer to patients only by their `P-xxxxxx` pseudonym and, for Cases, the case number.
2. **Then performance** — % within SLA and median time to contact; which queue /
   owner / record type carries the breaches.
3. **Note the caveats the report prints** — sources not readable, records with
   unknown contact time.

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--days N` — records created in the last N days (default 14).
- `--sla-hours H` — first outbound contact due within H hours (default 24).
- `--at-risk-pct P` — uncontacted past P% of the SLA are "at risk" (default 75).
- `--objects Case,Lead` — which objects to check (default both).
- `--record-types "intake,referral"` — record-type DeveloperName fragments to
  include (`*` = every record type).
- `--contact-types "Call,Email"` — Task/Event types counted as outreach.
- `--new-statuses "New"` — statuses meaning "not yet contacted".
- `--where "..."` — extra SOQL filter ANDed into each record query.
- `--list-rows N` — rows per detail table (default 20).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero on any breach in the window (open or late).
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## PHI handling

These skills run against orgs that hold protected health information, so the
safety rule is enforced in code, not in the prompt. `scripts/phi_guard.py` (a
verbatim copy of the repo's shared helper) is used as follows:

- **Allow-listed selects only.** Every SOQL select list (records, record types,
  tasks, events, emails, history) goes through `assert_safe_fields()`. Lead /
  Case Name, Email, Phone, address, Subject, Description, email bodies and
  comments are never selected — only Ids, statuses, priorities, origins, dates,
  record types and owner / queue names. History is read for `Field = 'Status'`
  only.
- **Pseudonyms + case numbers.** Patients are shown as `pseudonym(id)`. Case
  rows also show the `CaseNumber` so an authorized user can open the record in
  Salesforce; a case number alone doesn't identify a patient. Lead rows have no
  number and show "—". Raw Ids are never printed.
- **Ages, not dates.** Patient rows show age / time-to-contact, not timestamps.
- **Small cells suppressed.** Breakdown counts go through `small_cell()` (`<5`),
  and a median is only shown when it rests on at least the minimum cell size.
- **Banner.** Every report starts with `PHI_BANNER`.
- **Environment.**
  - `PHI_GUARD_SALT` — salt for pseudonyms. Set it in the scheduler env so a
    record keeps the same `P-xxxxxx` across runs (random per run otherwise).
  - `PHI_GUARD_MIN_CELL` — minimum cell size (default 5).

The model reading the report only ever sees aggregates and pseudonyms. This
**reduces** PHI exposure; it does not by itself make a workflow compliant. The
customer remains responsible for their BAA, access controls and HIPAA (or
equivalent) compliance.

## Wiring into a daily `/loop`

> Every weekday at 8am, run salesforce-health-outreach-sla against `hc-prod` with
> a 4-hour SLA for the Patient_Intake and Referral record types. Lead with
> patients still waiting past SLA and anything stuck unassigned in a queue.

Each iteration runs `python3 scripts/outreach.py --target-org hc-prod
--sla-hours 4 --record-types "Patient_Intake,Referral"`. In a CLI-less cron/CI
context, set `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` and `PHI_GUARD_SALT`, and add
`--fail-exit`.

## Gotchas

- **Wall-clock SLA, no business hours.** Age and time-to-contact are raw hours
  from `CreatedDate`; a Friday-evening inquiry breaches a 24h SLA on Saturday.
  Calibrate `--sla-hours` or scope with `--where` accordingly.
- **`--fail-exit` counts late contacts too.** Over a 14-day window a single
  late contact keeps the job red for two weeks; for a daily alert use a short
  `--days` (e.g. 2) so it reflects current breaches.
- **Record types are matched on DeveloperName fragments.** Health Cloud intake
  and referral record-type names vary by org; check the "Scope" line and adjust
  `--record-types`.
- **Contact time is when the activity was logged** (`CreatedDate`), so calls
  logged after the fact read as later than they happened.
- **Status-change detection needs field history** on Case / Lead Status. Without
  it, a record that moved off "New" with no logged activity shows as *unknown*.
- **Leads are matched by `WhoId`, Cases by `WhatId`.** A call logged against the
  patient's Contact (not the Case) won't count for that Case.

## Layout

```
salesforce-health-outreach-sla/
  SKILL.md
  scripts/
    outreach.py     # entry point: intake records, first-contact detection, breaches, aging, breakdowns
    phi_guard.py    # PHI guard: assert_safe_fields, pseudonym, small_cell, banner (shared helper)
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
```
