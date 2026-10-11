---
name: salesforce-hcp-engagement
description: Salesforce HCP engagement and field-coverage report for med-device / pharma field teams on Life Sciences Cloud, Health Cloud, or plain Accounts/Contacts flagged as healthcare professionals. Auto-detects the HCP model (Health Cloud HealthcareProvider, Person Accounts on a provider record type, or Contacts matched by a --hcp-filter), counts touches from completed Tasks, past Events and the Life Sciences / Consumer Goods Visit object, then reports per rep — HCPs in book (by owner or Territory2), HCPs not seen in --stale-days, call frequency vs target (flat --target-calls or per-tier targets on a detected Tier/Segment picklist), coverage % by tier — ranked by coverage gap, plus the list of uncovered top-tier HCPs. Use whenever the user wants to check HCP/physician/prescriber coverage, see which doctors a rep hasn't visited, measure call frequency or call-plan attainment, find tier-A/top-decile HCPs going dark, compare reps' territory coverage, or get a morning field-force engagement report — even if they don't say "skill", "SOQL", or "HCP". Also trigger when wiring a recurring coverage check into a scheduled /loop or cron run.
---

# Salesforce HCP Engagement (field coverage)

Answers the field manager's morning question: **is every HCP in each rep's book
actually being seen, at the cadence their tier calls for?**

The work is split on purpose:

- **`scripts/hcp.py` does the deterministic part** — detects how the org models
  HCPs, pulls touches (Tasks / Events / Visits), computes per-HCP last touch and
  calls-vs-target, rolls up per rep and per tier, and ranks reps by coverage gap.
- **You (Claude) do the judgement** — who to coach first, which uncovered top-tier
  HCPs matter most, whether a low-attainment rep has a territory problem (too many
  HCPs) or an activity problem, and whether the targets themselves look wrong.

Read-only (SOQL SELECTs + describe). Standard library only. Auth is assumed
connected — it borrows the `sf` CLI's auto-refreshing token, or
`SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` for headless runs.

## HCP model detection

Tried in order (force one with `--hcp-model`); the report's **Detected:** line
says which one was used.

| Model | How it's found | What an activity must point at |
|---|---|---|
| **Health Cloud `HealthcareProvider`** | Object is describable and has active rows | The provider record, or its `PractitionerId` (falls back to `AccountId` only if there's no practitioner link) |
| **Person Accounts (provider record type)** | `IsPersonAccount` exists + an Account record type named like Provider / HCP / Physician / Prescriber (or `--provider-record-types`) | The Account (`WhatId`) or its `PersonContactId` (`WhoId`) |
| **Contacts via `--hcp-filter`** | You pass a SOQL WHERE fragment, e.g. `"RecordType.DeveloperName='HCP'"` | The Contact (`WhoId`) only |

**Tier:** `--tier-field`, else the first picklist on the HCP object named like
Tier / Segment / Decile. Top tier = `--top-tiers`, else the first picklist value.
With no tier field every HCP is one tier `(all)`, and that tier counts as top.

**Touches:** completed Tasks (`IsClosed = true`) and past Events, matched on
`WhoId` / `WhatId` by `ActivityDate`; plus the `Visit` object if present
(`PlaceId`/`AccountId` + `ActualVisitStartTime`). Narrow to real calls with
`--activity-where "Type='Call'"`.

## Default run

```bash
python3 scripts/hcp.py --target-org <alias>
```

Counts calls over the last 30 days against 2 per HCP, and flags HCPs not seen in
60 days. With tiers:

```bash
python3 scripts/hcp.py --target-org <alias> --tier-targets "A=4,B=2,C=1"
```

## How to present the result

1. **Lead with the banner** — overall coverage %, how many top-tier HCPs are
   uncovered, overall call attainment.
2. **Then the reps table, worst first.** Name the 2–3 reps with the biggest
   top-tier gap and say whether it's coverage (HCPs never seen) or frequency
   (seen, but under target).
3. **List the uncovered top-tier HCPs** by name with rep and last touch — that's
   the action list. HCP names are fine to show: they are business contacts.
4. **Coverage by tier** in one line ("A 62%, B 81%, C 90%"), and call out an
   inverted pattern (low tiers covered better than high) — that's a call-plan
   problem, not a rep problem.
5. Quiet day: banner + "no top-tier gaps", done.

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--days N` — call-frequency period; touches in this window count against the
  target (default 30).
- `--stale-days N` — an HCP with no touch in this many days is uncovered (default 60).
- `--target-calls N` — call target per HCP per period when no tier target applies
  (default 2).
- `--tier-field FIELD` / `--tier-targets "A=4,B=2"` / `--top-tiers A,Tier1` —
  tier field, per-tier targets, which tiers count as top.
- `--hcp-model auto|healthcareprovider|personaccount|contact` — force the model.
- `--hcp-filter "<Contact WHERE fragment>"` — select HCP Contacts (implies `contact`).
- `--provider-record-types A,B` — Account record types for provider Person Accounts.
- `--where "..."` — extra SOQL filter on the HCP query (e.g. one specialty).
- `--activity-where "Type='Call'"` — extra filter on Tasks/Events.
- `--no-visits` — ignore the `Visit` object even if present.
- `--by owner|territory` — assign HCPs to reps by record owner (default) or by
  Enterprise Territory Management (`ObjectTerritory2Association` →
  `UserTerritory2Association`).
- `--list-rows N` — rows per detail table (default 25).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if any top-tier HCP is uncovered beyond `--stale-days`.
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## PHI handling

This skill reads **provider** records, not patient records, so it prints HCP
names. It still ships `scripts/phi_guard.py` (a verbatim copy of the repo's
canonical helper) and runs every select list through `assert_safe_fields()`:

- The HCP select allows exactly `Name` (the provider's name) and the owner-name
  path via `extra_allow` — HCPs are business contacts whose names a field team
  already works with. Anything else PHI-shaped (birthdate, email, phone, address,
  free text) is refused, so a mis-aimed `--hcp-filter` that matches patients
  can't pull identifying details.
- Activity queries select ids and dates only — never `Subject` or `Description`,
  which on a life-sciences org can mention patients.
- `PHI_GUARD_SALT` / `PHI_GUARD_MIN_CELL` are not used by this report (no
  pseudonyms or suppressed cells) but are honoured by the shared helper.

This reduces exposure; it is not a compliance certification. If your org mixes
patients into the same Contact/Account records as HCPs, scope the run tightly with
`--hcp-filter` / `--provider-record-types`, and you remain responsible for your
BAA and compliance obligations.

## Wiring into a daily `/loop`

> Every Monday at 7am, run salesforce-hcp-engagement against `lsc-prod` with
> tier targets A=4,B=2,C=1. Lead with any tier-A HCP not seen in 60 days and the
> rep who owns them, then the three reps with the biggest coverage gap.

Each iteration runs `python3 scripts/hcp.py --target-org lsc-prod --tier-targets "A=4,B=2,C=1"`.
In a CLI-less cron/CI context, set `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` and add
`--fail-exit` to go red only when a top-tier HCP goes uncovered.

## Gotchas

- **Object model is detected, not guaranteed.** `HealthcareProvider` field names
  (`PractitionerId`, `IsActive`) and `Visit` link/date fields vary by cloud and
  release; the script picks whichever of the known names describe returns and
  says what it used. If the Detected line looks wrong, force `--hcp-model` /
  `--hcp-filter`.
- **Facility activity doesn't count.** An activity logged only against a
  hospital Account is *not* credited to every HCP there — only activities on the
  HCP's own record/contact count. Teams that log calls on the facility will look
  under-covered.
- **Any user's touch counts.** Coverage credits a touch by anyone (rep, MSL,
  KAM), not just the assigned rep.
- **Tasks need an `ActivityDate`.** Completed Tasks with a blank due date aren't
  counted; "Log a Call" sets it, but imported/integrated activity may not.
- **`EventRelation` is ignored** — an Event with several HCP invitees only counts
  for its primary `WhoId`.
- **No tier field = everyone is top tier**, so `--fail-exit` fires on any
  uncovered HCP. Pass `--tier-field` / `--top-tiers` to be precise.
- **Large orgs:** Tasks/Events in the window are pulled and matched in memory.
  Use `--activity-where` to keep that small.

## Layout

```
salesforce-hcp-engagement/
  SKILL.md
  scripts/
    hcp.py          # entry point: HCP model detect, touches, per-rep/tier coverage
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
    phi_guard.py    # PHI-safe field guard (verbatim copy of .shared/phi_guard.py)
```
