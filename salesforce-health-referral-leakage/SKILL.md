---
name: salesforce-health-referral-leakage
description: Salesforce Health Cloud referral-leakage monitor — "which referring providers stopped sending us patients?" Auto-detects the referral model (ClinicalServiceRequest, Lead with a Referral record type, or a custom Referral__c), counts inbound referrals per referring provider / facility per rolling week over the last 12 weeks, and flags providers whose last-4-week volume dropped past a threshold vs their prior weekly average, providers who went to zero, and new referrers — plus a received → scheduled → completed status funnel and referral-to-first-appointment lag. PHI-safe by construction: providers are named, patients never are. Use whenever the user asks about referral leakage, referral volume by provider or physician, referring physicians or practices that went quiet, top referrers, referral trends, referral conversion / funnel, time from referral to first appointment, or a weekly physician-liaison / provider-relations report on a Health Cloud org — even if they don't say "skill" or "SOQL". Also trigger when wiring a weekly referral-leakage check into a scheduled /loop or cron run.
---

# Salesforce Health Cloud Referral Leakage (by referring provider)

Which referring providers and facilities **stopped sending patients**. Counts
inbound referrals per referrer in rolling 7-day weeks and compares the last 4
weeks against each referrer's own prior baseline.

- **`scripts/referrals.py` does the deterministic part** — detect the referral
  model by describe, bin referrals per referrer per week, flag went-to-zero /
  dropped / new referrers, build the status funnel and appointment lag, with
  every select list checked by the PHI guard.
- **You (Claude) do the read** — lead with the referrers who went to zero (lost
  volume), then the biggest drops, say whether the overall weekly volume is
  actually down or just shifting between referrers, and suggest who a physician
  liaison should call first. You only ever see provider names, aggregates and
  pseudonyms — never a patient.

Read-only (describe + SOQL SELECTs). Standard library only. Auth is assumed
connected — it borrows the `sf` CLI's auto-refreshing token, or
`SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` for headless runs.

## Referral model detection

Checked in this order; the report says which one it used:

| Model | Object | Referrer |
|---|---|---|
| **Health Cloud standard** | `ClinicalServiceRequest` | `RequesterId` or a `Referring*` lookup, found by describe |
| **Patient-referral Lead** | `Lead` with an active record type whose DeveloperName contains `Referral` | a `Referring*` lookup (e.g. `HealthCloudGA__ReferringPractitioner__c`), found by describe |
| **Custom** | first `*Referral__c` object in the org | a `Referring*` / `Referred_By*` lookup, found by describe |

If an object exposes several referrer lookups (practitioner *and* organization,
say) the report names the others so you can rerun grouped by facility instead.

## Default run

```bash
python3 scripts/referrals.py --target-org <alias>
```

## How to present the result

1. **Lead with the banner** — referrers that went to zero first (sorted by the
   baseline they used to send — the biggest lost volume), then the ones that
   dropped past `--drop-pct`.
2. **Then context** — is total weekly volume down, or did volume move to new
   referrers? Name the new referrers as the good news.
3. **Funnel and lag** — a referral that arrives but never gets scheduled is
   leakage too; call out a weak received → scheduled rate or a long lag.
4. Keep it provider-level. Never ask for or speculate about individual patients.

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--weeks N` — rolling weeks analysed (default 12, minimum 6). Last 4 vs the rest.
- `--drop-pct P` — flag a referrer whose last-4-week weekly rate fell more than P%
  vs their prior weekly average (default 50).
- `--min-prior N` — minimum referrals in the prior window before drop / zero
  flags apply (default 4) — keeps one-off referrers out of the alerts.
- `--model csr|lead|custom` — force a model instead of auto-detecting.
- `--object NAME` — custom referral object (with `--model custom`).
- `--referrer-field NAME` — group by this lookup instead of the detected one
  (patient-shaped lookups are refused).
- `--appointment-field NAME` — first-appointment date field for the lag
  (default: detected by keywords like *appointment* / *scheduled*).
- `--date-field NAME` — what dates a referral (default `CreatedDate`).
- `--scheduled-statuses` / `--completed-statuses` — comma keyword lists that map
  your status values onto the funnel.
- `--where "Type='Referral'"` — extra SOQL filter (e.g. scope a shared
  `ClinicalServiceRequest` to referrals only).
- `--list-rows N` — rows per detail table (default 20).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if any referrer dropped or went to zero.
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## PHI handling

These skills run against orgs that hold protected health information, so the
safety rule is enforced in code, not in the prompt. `scripts/phi_guard.py` (a
verbatim copy of the repo's shared helper) is used as follows:

- **Allow-listed selects only.** Every SOQL select list goes through
  `assert_safe_fields()`, which refuses patient Name / Birthdate / Email / Phone /
  address / Description / Subject / Comments and MRN/DOB-like custom fields. The
  script selects Ids, dates, statuses, record types and the referrer lookup —
  the patient lookup is never selected at all.
- **Providers are named, patients never.** The one explicit allow-list entry is
  the referrer relationship's `.Name` (a provider / facility — a business entity
  or HCP). A referrer lookup that looks patient-shaped is refused.
- **Small cells suppressed.** Per-referrer and weekly counts go through
  `small_cell()`, so a count below the minimum cell size prints as `<5`; the
  lag is only reported when enough referrals have an appointment date.
- **Banner.** Every report starts with `PHI_BANNER`.
- **Environment.**
  - `PHI_GUARD_SALT` — salt for pseudonyms. Set it in the scheduler env so
    tokens are stable across runs (a random per-run salt is used otherwise).
  - `PHI_GUARD_MIN_CELL` — minimum cell size (default 5).

The upshot: the model reading the report only ever sees aggregates, provider
names and pseudonyms. This **reduces** PHI exposure; it does not by itself make
a workflow compliant. The customer remains responsible for their BAA, access
controls and HIPAA (or equivalent) compliance.

## Wiring into a daily `/loop`

> Every Monday at 8am, run salesforce-health-referral-leakage against `hc-prod`.
> Lead with referring providers that went to zero, then the biggest drops, and
> tell me whether total referral volume is actually down.

Each iteration runs `python3 scripts/referrals.py --target-org hc-prod`. In a
CLI-less cron/CI context, set `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` (and
`PHI_GUARD_SALT`) and add `--fail-exit`. Weekly cadence suits this signal
better than daily.

## Gotchas

- **Object-model assumptions.** Health Cloud orgs vary a lot. Detection is by
  describe + keyword (*referring*, *referrer*, *requester*); if it picks the
  wrong lookup, pass `--referrer-field`. `ClinicalServiceRequest` is also used
  for non-referral service requests in some orgs — scope with `--where`.
- **Funnel mapping is heuristic.** Status values are mapped to received /
  scheduled / completed / declined by keyword (the raw status table shows the
  mapping). Override with `--scheduled-statuses` / `--completed-statuses`. On
  the Lead model, `IsConverted = true` counts as completed.
- **Rolling weeks, not calendar weeks.** Week 0 is the last 7 days ending now,
  so there's no partial-week dip on a Monday run.
- **Relative signals can hint at small counts.** The % change and trend
  sparkline are relative, so a reader could sometimes back out a suppressed
  per-referrer count. These rows describe referrer volume and carry no patient
  attribute; raise `PHI_GUARD_MIN_CELL` or drop the trend if your policy needs
  stricter handling.
- **Referrals with no referrer set** are counted in the weekly total and noted,
  but excluded from per-provider tables.

## Layout

```
salesforce-health-referral-leakage/
  SKILL.md
  scripts/
    referrals.py    # entry point: model detection, per-referrer weekly bins, flags, funnel, lag
    phi_guard.py    # PHI guard: assert_safe_fields, pseudonym, small_cell, banner (shared helper)
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
```
