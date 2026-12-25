---
name: salesforce-health-care-plan-gaps
description: Salesforce Health Cloud care-plan gap monitor — overdue care-plan work for care coordinators and care-management leads. Auto-detects the care-plan model (newer CarePlan / CarePlanActivity / GoalAssignment, or legacy HealthCloudGA Case-with-CarePlan-record-type + Tasks + CarePlanGoal__c) and reports overdue care-plan tasks and activities, high-priority overdue items, missed follow-ups, goals past their target date, and care plans with no activity in N days, broken down by owner / queue, care team and care program — under a Needs-attention / All-clear banner. Patients appear only as salted pseudonyms. Use whenever the user wants to find overdue care-plan tasks, slipping or stale care plans, missed patient follow-ups, goals past target, care-coordinator or care-team workload gaps, or a morning care-management report on a Health Cloud org — even if they don't say "skill" or "SOQL". Also trigger when wiring a daily care-plan gap check into a scheduled /loop or cron run.
---

# Salesforce Health Cloud Care-Plan Gaps (overdue care-plan work)

What's **slipping** on open care plans. Reads open care plans and their tasks,
activities and goals, and surfaces overdue work worst-first.

- **`scripts/careplans.py` does the deterministic part** — detect the care-plan
  model by describe, collect overdue tasks / activities / goals and stale plans,
  and roll them up by owner, care team and care program, with every select list
  checked by the PHI guard.
- **You (Claude) do the read** — lead with high-priority overdue items and missed
  follow-ups, say which coordinator / team / program the gaps cluster in, and
  separate a workload problem (one owner with everything overdue) from a process
  problem (overdue everywhere). You only see aggregates and pseudonyms.

Read-only (describe + SOQL SELECTs). Standard library only. Auth is assumed
connected — it borrows the `sf` CLI's auto-refreshing token, or
`SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` for headless runs.

## Care-plan model detection

| Model | Plans | Work items | Goals |
|---|---|---|---|
| **new** (Integrated Care Management) | `CarePlan` (open = status not completed/closed/cancelled/…) | `CarePlanActivity` + Tasks whose `WhatId` is a CarePlan | `GoalAssignment` |
| **legacy** (HealthCloudGA) | `Case` with an active `CarePlan` record type, `IsClosed = false` | Tasks on those Cases | `*CarePlanGoal__c` (e.g. `HealthCloudGA__CarePlanGoal__c`) |

The care-plan link, due/target date, priority, type, patient, care-program and
care-team fields are found by describe + keyword; the report says what it used
and skips any piece it can't find.

## What it flags

| Signal | How |
|---|---|
| **High-priority overdue** | Open task / activity / goal past due with a priority matching `--high-priorities`. Drives `--fail-exit`. |
| **Missed follow-ups** | Overdue items whose Type / TaskSubtype / category matches `--followup-types`. |
| **Goals past target** | Goal not achieved/closed with a target date before today. |
| **Stale care plans** | Open plan with no task / activity / goal modified in `--stale-days` (plans created inside the window aren't stale). |
| **Breakdowns** | Open plans, overdue, high-priority, goals past target and stale plans by owner / queue, care team, care program. |

## Default run

```bash
python3 scripts/careplans.py --target-org <alias>
```

## How to present the result

1. **Lead with the banner** — high-priority overdue first, then missed
   follow-ups. Refer to patients only by their `P-xxxxxx` pseudonym.
2. **Then where it clusters** — the owner / care-team / program breakdowns.
3. **Then the slow burn** — goals past target and stale plans: patients nobody
   has touched in weeks.
4. Don't try to guess who a pseudonym is; an authorized user looks it up in the org.

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--model new|legacy` — force a model instead of auto-detecting.
- `--stale-days N` — open plan with nothing touched in N days is stale (default 14).
- `--high-priorities "high,urgent,critical"` — priority keywords counted as high.
- `--followup-types "follow"` — type keywords that mark a follow-up.
- `--where "..."` — extra SOQL filter on the care-plan query (scope to a program,
  owner, record type…).
- `--list-rows N` — rows per detail table (default 20).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if any high-priority item is overdue.
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## PHI handling

These skills run against orgs that hold protected health information, so the
safety rule is enforced in code, not in the prompt. `scripts/phi_guard.py` (a
verbatim copy of the repo's shared helper) is used as follows:

- **Allow-listed selects only.** Every SOQL select list goes through
  `assert_safe_fields()`. Plan / task / goal `Name`, `Subject`, `Description`,
  comments and any patient Name / Birthdate / Email / Phone / address fields are
  never selected. The script selects Ids, statuses, priorities, types, dates,
  owner / queue names and care-program / care-team names (explicitly
  allow-listed — they are program and team names, not patient data).
- **Pseudonyms + case numbers.** A patient is shown as `pseudonym(id)` — the
  plan's patient lookup when one exists, else the plan Id. On the legacy model
  (plans are Cases) rows also show the plan's `CaseNumber`, so an authorized
  user can open it in Salesforce; the newer CarePlan model has no number and
  shows "—". Raw Ids are never printed.
- **Ages, not dates.** Patient rows show *days overdue* / *days since last touch*
  rather than calendar dates.
- **Small cells suppressed.** Breakdown counts go through `small_cell()` and
  print as `<5` below the minimum cell size.
- **Banner.** Every report starts with `PHI_BANNER`.
- **Environment.**
  - `PHI_GUARD_SALT` — salt for pseudonyms. Set it in the scheduler env so a
    patient keeps the same `P-xxxxxx` across daily runs (random per run otherwise).
  - `PHI_GUARD_MIN_CELL` — minimum cell size (default 5).

The model reading the report only ever sees aggregates and pseudonyms. This
**reduces** PHI exposure; it does not by itself make a workflow compliant. The
customer remains responsible for their BAA, access controls and HIPAA (or
equivalent) compliance.

## Wiring into a daily `/loop`

> Every weekday at 7:30am, run salesforce-health-care-plan-gaps against `hc-prod`
> with a 10-day stale threshold. Lead with high-priority overdue items and missed
> follow-ups, then tell me which care team is furthest behind.

Each iteration runs `python3 scripts/careplans.py --target-org hc-prod
--stale-days 10`. In a CLI-less cron/CI context, set `SF_ACCESS_TOKEN` +
`SF_INSTANCE_URL` and `PHI_GUARD_SALT`, and add `--fail-exit`.

## Gotchas

- **Object-model assumptions.** Field names on `CarePlanActivity`,
  `GoalAssignment` and `CarePlanGoal__c` vary by Health Cloud release and org
  setup; due / target dates, priority and type are matched by keyword. If a
  section says it found nothing, check the object's fields in Setup.
- **"Open" is keyword-based on the new model.** CarePlan / activity / goal
  statuses containing *completed, closed, cancelled, inactive, revoked, ended,
  achieved, discharged…* count as closed. Legacy plans use `Case.IsClosed`.
- **Tasks are linked by `WhatId`.** Tasks logged against the patient (WhoId) but
  not the plan aren't counted as care-plan work.
- **Staleness uses `LastModifiedDate`** of tasks / activities / goals (plus
  `LastActivityDate` when the plan object has it). Automated updates count as a
  touch.
- **Owner falls back to the plan owner** when an activity or goal has no owner
  field. Queue-owned plans are tagged `(queue)`.
- **Large orgs:** child records are fetched in 200-plan chunks, so expect a few
  queries per thousand open plans.

## Layout

```
salesforce-health-care-plan-gaps/
  SKILL.md
  scripts/
    careplans.py    # entry point: model detection, overdue tasks/activities/goals, stale plans, breakdowns
    phi_guard.py    # PHI guard: assert_safe_fields, pseudonym, small_cell, banner (shared helper)
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
```
