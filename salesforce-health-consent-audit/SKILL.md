---
name: salesforce-health-consent-audit
description: Read-only consent and communication-preference audit for Health Cloud / Life Sciences / healthcare Salesforce orgs — finds contacts and patients who are missing consent, have expired consent, or have opted out, before anyone does outreach. Uses the Salesforce consent data model (Individual, ContactPointTypeConsent, ContactPointConsent, AuthorizationFormConsent, DataUsePurpose) plus the legacy HasOptedOutOfEmail / DoNotCall / HasOptedOutOfFax fields on Contact and Lead, and reports % with no Individual link, consent state per channel (email / phone / SMS), coverage per DataUsePurpose, stale authorization forms, a breakdown by owner and record type, and the critical list — members of active Campaigns who are opted out or lack current consent for that campaign's channel. Patients appear only as pseudonyms. Use whenever the user wants to check consent before a campaign, audit opt-outs or communication preferences, find patients/HCPs without consent, check DataUsePurpose or authorization-form coverage, verify a campaign list is clean, or get a recurring privacy/consent report — even if they don't say "skill" or "SOQL". Also trigger when wiring a pre-send consent check into a scheduled /loop or cron run.
---

# Salesforce Health Consent Audit (pre-outreach)

Answers: **if we sent today's campaigns, who would we be contacting without
consent — or against an explicit opt-out?** And more broadly, how complete is
consent capture across the contact/patient base?

The work is split on purpose:

- **`scripts/consent.py` does the deterministic part** — detects which consent
  objects exist, loads them, evaluates every in-scope Contact per channel
  (consented / expired / opted out / none), computes coverage per
  DataUsePurpose and authorization form, breaks down by owner and record type,
  and checks every member of an active Campaign against that campaign's channel.
- **You (Claude) do the judgement** — which campaigns to pause, whether the gap
  is a capture problem (no Individual / no consent records at all) or a
  preference problem (explicit opt-outs), and which owners need to clean up.

Read-only (SOQL SELECTs + describe). Standard library only. Auth is assumed
connected — it borrows the `sf` CLI's auto-refreshing token, or
`SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` for headless runs.

## How consent is evaluated

Per person and channel (email / phone / SMS), first match wins:

1. **Opted out** — legacy checkbox (`HasOptedOutOfEmail` for email, `DoNotCall`
   for phone *and* SMS), `Individual.HasOptedOutSolicit`, or the most recent
   currently-effective consent record for that channel is `OptOut`.
2. **Consented** — a currently-effective `OptIn` (`EffectiveFrom` ≤ now <
   `EffectiveTo`) captured within `--max-age-days`.
3. **Expired / stale** — an `OptIn` exists but is past `EffectiveTo` or older
   than `--max-age-days`.
4. **No consent record.**

Consent records are matched through the person's Contact id, `IndividualId`,
and (person accounts) `AccountId`: `ContactPointTypeConsent.PartyId` by
`ContactPointType` (Email / Phone / SMS), and `ContactPointConsent` via its
`ContactPointEmail` / `ContactPointPhone` parent (an SMS-capable phone also
counts for SMS).

Campaign channel comes from `Campaign.Type` (Email → email; Telemarketing /
Phone / Call → phone; SMS / Text / Mobile → sms), else `--campaign-channel`.

## Default run

```bash
python3 scripts/consent.py --target-org <alias>
```

Scope to patients and a 2-year consent lifetime:

```bash
python3 scripts/consent.py --target-org <alias> --record-types Patient --max-age-days 730
```

## How to present the result

1. **Lead with the critical list.** Opted-out people in an active campaign are a
   stop-the-send problem — name the campaign(s) and the count. No/expired
   consent is next. Give the pseudonyms only so an authorized user can look
   them up; never try to identify anyone.
2. **Then capture health**: % with no Individual link, % consented per channel,
   DataUsePurpose coverage. One line each; flag a channel with near-zero consent
   as "not being captured at all" rather than as a list of offenders.
3. **Owner / record-type breakdown** — point at the owners/record types driving
   the gap. Counts under the minimum cell size show as `<5`; don't speculate
   about them.
4. If the Detected line says no consent records exist, say so plainly: only hard
   opt-outs could be checked, and consent cannot be confirmed for anyone.

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--days N` — a Contact is in scope if modified or active in the last N days
  (default 365; `0` = every Contact).
- `--max-age-days N` — consent captured longer ago than this counts as stale
  (default 365; `0` = never stale).
- `--channels email,phone,sms` — channels to audit (default all three).
- `--record-types A,B` — only Contacts on these record types (DeveloperName),
  e.g. patients.
- `--where "..."` — extra SOQL filter on the Contact population.
- `--campaign-channel email|phone|sms` — channel for active Campaigns whose
  Type doesn't name one (default email).
- `--no-leads` — skip Lead campaign members.
- `--list-rows N` — rows per detail table (default 50).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if **anyone** opted-out or unconsented is a
  member of an active Campaign.
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## PHI handling

Contacts in a Health Cloud org are frequently patients. The rule is enforced in
code (`scripts/phi_guard.py`, a verbatim copy of the repo's canonical helper):

- **No identifying fields are selected.** `assert_safe_fields()` runs on every
  Contact / Lead / Individual / consent / CampaignMember select list. Name,
  email, phone, birthdate and address are never selected; `ContactPointEmail` /
  `ContactPointPhone` are read for `ParentId` / `IsSmsCapable` only, never the
  address or number.
- **Reachability without the data.** "Has an email / phone" is computed with
  `WHERE Email != null` queries that return Ids only.
- **Patients appear only as `pseudonym(id)`** (`P-xxxxxx`) in the critical list.
  Owner names (users), campaign names, record-type and DataUsePurpose labels are
  configuration, not patient data, and are shown.
- **Breakdown counts use `small_cell()`** (and the matching % is hidden), and the
  report opens with `PHI_BANNER`.
- `PHI_GUARD_SALT` — set it in the scheduler env so tokens are stable across
  runs (otherwise a random per-run salt is used). `PHI_GUARD_MIN_CELL` — minimum
  cell size (default 5).

The model only ever sees aggregates and pseudonyms. This **reduces** exposure;
it does not make the workflow HIPAA-compliant, and it is not legal advice on
what consent your outreach requires. You remain responsible for your BAA,
consent policy and compliance obligations.

## Wiring into a daily `/loop`

> Every weekday at 7am, run salesforce-health-consent-audit against `hc-prod`
> for record type Patient. If any opted-out or unconsented patient is in an
> active campaign, lead with which campaigns and how many; otherwise one line.

Each iteration runs `python3 scripts/consent.py --target-org hc-prod --record-types Patient`.
In a CLI-less cron/CI context, set `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` (and
`PHI_GUARD_SALT`) and add `--fail-exit` so the job goes red before a bad send.

## Gotchas

- **Object availability varies.** The consent objects need Data Protection and
  Privacy (and, for `AuthorizationFormConsent` / `DataUsePurpose`, the
  related features) enabled and visible to the running user. The Detected line
  lists what was found; anything missing is skipped. If no consent *records*
  exist, "no consent" can't be evaluated and only opt-outs are flagged.
- **SMS is modelled loosely.** There's no standard SMS opt-out checkbox, so
  `DoNotCall` is treated as an SMS opt-out too, and SMS consent is any
  `ContactPointTypeConsent` with type SMS/Text/Mobile or a consent on an
  SMS-capable `ContactPointPhone`. If your org stores SMS consent elsewhere
  (custom fields, a messaging package), this will under-count it.
- **Purpose-blind per-channel state.** Channel state uses the latest effective
  record for that channel regardless of `DataUsePurpose`; the purpose table is
  where per-purpose coverage shows. A campaign for a specific purpose may need a
  stricter check than "any OptIn on the channel".
- **Campaign channel is inferred from `Campaign.Type`.** Unrecognised types
  (Webinar, Conference, Direct Mail) use `--campaign-channel`.
- **Consent tables are full-scanned** (they're narrow: ids, status, dates). On
  very large orgs that's many pages — scope the population with `--days`,
  `--record-types` or `--where`.
- **"Active" is a proxy** (modified or activity in `--days`); Contact has no
  standard active flag.

## Layout

```
salesforce-health-consent-audit/
  SKILL.md
  scripts/
    consent.py      # entry point: consent model load, per-channel evaluation, campaign check
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
    phi_guard.py    # PHI guard: assert_safe_fields / pseudonym / small_cell (verbatim copy)
```
