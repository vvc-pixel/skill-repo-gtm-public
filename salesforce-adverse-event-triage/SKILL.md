---
name: salesforce-adverse-event-triage
description: Compliance alert for pharma / med-device / life-sciences Salesforce orgs that screens recent open Cases for possible adverse events (AEs) and product complaints that have NOT been routed to the AE/complaint record type or queue. Runs a deterministic keyword/regex screen (injury, hospitalized, allergic reaction, death, malfunction, burn, rash, overdose, side effect, defect, recall, lot number, …) over Subject + Description, skips cases already in the AE record types/queues (configured or auto-detected), and reports each suspect with matched terms, hours since creation vs a regulatory reporting clock, owner/queue, product, a pseudonymized case/patient token, and a PHI-redacted snippet for a semantic second pass. Use whenever the user wants to catch unrouted adverse events or product complaints, check pharmacovigilance intake, find safety cases sitting in the wrong queue, audit case routing for AEs, or get a daily/hourly AE triage sweep — even if they don't say "skill", "SOQL", or "pharmacovigilance". Also trigger when wiring an AE screen into a scheduled /loop or cron run.
---

# Salesforce Adverse-Event Triage (unrouted AE / complaint screen)

Finds the cases that read like an **adverse event or product complaint** but are
still sitting in a general support queue — the ones that can quietly run out a
regulatory reporting clock.

> **This is a screening aid, not a replacement for your pharmacovigilance
> process.** It can miss AEs (no keyword hit, text in an attachment, another
> language) and it will flag noise. Your PV team's intake, triage and reporting
> procedures remain the system of record; use this as an extra net, never as the
> reason a case was or wasn't reported.

The work is split on purpose:

- **`scripts/ae_triage.py` does the deterministic part** — detects the AE/complaint
  record types and queues, pulls open Cases created in `--days` that are *not*
  already routed there, runs a fixed keyword/regex screen (`AE_TERMS` +
  `--extra-terms`) over Subject + Description, and computes hours since creation
  against `--report-hours`. Raw text is screened in memory and only ever printed
  after `redact()` + truncation.
- **You (Claude) do the semantic second pass** — read each redacted snippet and
  judge: likely AE / product complaint (route now) vs noise ("reaction to the new
  pricing", "complaint about hold times"). Report the likely-true ones first.

Read-only (SOQL SELECTs + describe). Standard library only. Auth is assumed
connected — it borrows the `sf` CLI's auto-refreshing token, or
`SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` for headless runs.

## Default run

```bash
python3 scripts/ae_triage.py --target-org <alias>
```

Screens open Cases from the last 2 days against a 24-hour clock. Be explicit
about routing in production so auto-detection can't guess wrong:

```bash
python3 scripts/ae_triage.py --target-org <alias> \
  --ae-record-types Adverse_Event,Product_Complaint --ae-queues "PV Intake,Complaints"
```

## How to present the result

1. **Lead with the banner** — how many suspected unrouted cases, how many with
   serious terms (🔴 death / hospitalization / anaphylaxis / overdose / seizure /
   life-threatening), how many are already past the clock (⛔).
2. **Do the semantic pass.** For each snippet, give a one-line verdict — *likely
   AE*, *likely product complaint*, *probably noise* — with the reason. Order:
   likely-true + serious + least time left first.
3. **For each likely-true case** give case number, token, hours left, current
   owner/queue, and "route to <AE queue/record type>". Never try to reconstruct
   who the patient is; the token is for an authorized human to look up.
4. Say what was detected (record types / queues). If nothing was detected, say
   every open case was screened and recommend passing `--ae-record-types` /
   `--ae-queues`.
5. Clean run: banner + "nothing unrouted", done.

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--days N` — screen open Cases created in the last N days (default 2).
- `--report-hours H` — reporting clock from Case creation (default 24). Set it to
  your internal SOP window, which is usually tighter than the regulatory one.
- `--ae-record-types A,B` — AE/complaint Case record types (DeveloperName or
  label). Default: auto-detect names like Adverse / Complaint / PV /
  Pharmacovigilance / Safety / MDR.
- `--ae-queues A,B` — AE/complaint queues (Name or DeveloperName). Default:
  auto-detect by the same name patterns.
- `--extra-terms a,b` — extra whole-word screening terms (e.g. product-specific
  symptoms, other-language terms).
- `--text-fields F1,F2` — extra Case free-text fields to screen
  (e.g. `Complaint_Details__c`); redacted like Description.
- `--where "..."` — extra SOQL filter (e.g. `"Origin != 'Internal'"`).
- `--snippet-chars N` — truncate each redacted snippet (default 300).
- `--list-rows N` — max suspected cases listed (default 50).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero on **any** suspected unrouted AE/complaint.
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## PHI handling

Case text in a life-sciences org routinely contains patient names, contact
details, dates of birth and medical history. The rule is enforced in code
(`scripts/phi_guard.py`, a verbatim copy of the repo's canonical helper):

- **Select lists are checked.** `assert_safe_fields()` runs on the Case select.
  `Subject`, `Description` and any `--text-fields` are the only free-text fields
  allowed (via `extra_allow`), and they are consumed in exactly one place:
  screened in memory, then `redact()`ed and truncated before printing.
  `Account.Name` is never selected — on a Person Account org it *is* the patient.
- **Patients appear only as pseudonyms.** The case's Contact is printed as
  `pseudonym(ContactId)` (`P-xxxxxx`); the case itself as `C-xxxxxx` plus its
  CaseNumber (an internal ticket number, not a patient identifier). Product is
  the catalog product name only — not the asset name or serial number (device
  serials are a HIPAA identifier, and asset names are often free-typed).
- **`redact()` is best-effort.** It masks emails, URLs, phones, SSN/MRN/ID-like
  tokens, dates, long numbers and capitalized name pairs (over-redacting product
  names too — the safe direction). It will not catch everything, e.g. a single
  lowercase name or an unusual identifier format.
- **Breakdowns use `small_cell()`** and the report opens with `PHI_BANNER`.
- `PHI_GUARD_SALT` — set it in the scheduler env so tokens are stable across
  runs (otherwise a random per-run salt is used and tokens change every run).
  `PHI_GUARD_MIN_CELL` — minimum cell size for suppressed counts (default 5).

The model only ever sees aggregates, pseudonyms and redacted snippets. This
**reduces** exposure; it does not make the workflow HIPAA-compliant on its own.
You remain responsible for your BAA, access controls and compliance obligations.

## Wiring into a daily `/loop`

> Every 4 hours, run salesforce-adverse-event-triage against `pharma-prod` with
> record types Adverse_Event,Product_Complaint, queue "PV Intake" and a 24h clock.
> Do the semantic pass and tell me only the likely-true AEs and complaints, most
> urgent first, with hours left and where to route them.

Each iteration runs
`python3 scripts/ae_triage.py --target-org pharma-prod --ae-record-types Adverse_Event,Product_Complaint --ae-queues "PV Intake"`.
In a CLI-less cron/CI context, set `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` (and
`PHI_GUARD_SALT`) and add `--fail-exit` so the job goes red on any suspect.
Run it more often than daily — a once-a-day sweep eats most of a 24h clock.

## Gotchas

- **Recall over precision.** Terms like "reaction", "complaint", "burn" and
  "leak" fire on plenty of non-AE cases. That's deliberate; the semantic pass is
  where noise is removed. Don't tune the list down to silence noise without PV
  sign-off.
- **Auto-detection is name-based.** A record type called `Workplace_Safety` will
  be treated as AE intake; an AE queue called `Team 7` won't be found. Pass
  `--ae-record-types` / `--ae-queues` explicitly for production use.
- **English only, text fields only.** Attachments, emails (`EmailMessage`),
  chat transcripts and comments aren't screened. Add other-language terms with
  `--extra-terms` and custom text fields with `--text-fields`.
- **The clock starts at `CreatedDate`**, which is when Salesforce got the case —
  not necessarily when your company first became aware of the event.
- **Open cases only.** A case closed without routing is invisible here.
- **Redaction ≠ de-identification.** See PHI handling.

## Layout

```
salesforce-adverse-event-triage/
  SKILL.md
  scripts/
    ae_triage.py    # entry point: routing detect, keyword screen, clock, redacted snippets
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
    phi_guard.py    # PHI guard: assert_safe_fields / redact / pseudonym / small_cell (verbatim copy)
```
