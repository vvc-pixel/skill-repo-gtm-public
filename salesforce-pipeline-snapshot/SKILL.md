---
name: salesforce-pipeline-snapshot
description: Point-in-time Salesforce open-pipeline dashboard for a connected org. Rolls up open Opportunities into a headline (open count, total value, weighted value, average deal size) and breakdowns by stage (in pipeline order), close month, forecast category, and owner, plus an aging distribution, a stale-deal count, and — if you pass a target/quota — a coverage ratio and gap. Use whenever the user wants a pipeline snapshot or dashboard, total or weighted open pipeline, pipeline by stage / owner / close month / forecast category, pipeline coverage vs quota, aging or stale open opportunities, or a morning sales-pipeline rollup — even if they don't say "skill" or "SOQL". This is the where-things-stand companion to deal/opportunity movement (what changed). Also trigger when wiring a daily pipeline snapshot into a scheduled /loop or cron run.
---

# Salesforce Pipeline Snapshot (point-in-time dashboard)

Where the pipeline **stands** right now — the companion to opportunity/deal
*movement* (what changed). Pulls open Opportunities and rolls them up into a
single dashboard.

- **`scripts/pipeline.py` does the deterministic part** — headline totals,
  breakdowns by stage / close month / forecast category / owner, an aging
  distribution, a stale count, and coverage against a target.
- **You (Claude) do the read** — lead with the headline and coverage, flag where
  the pipeline is thin (a stage or month gap, weak coverage), and name the stale
  chunk that's inflating the raw number.

Read-only (SOQL SELECTs). Standard library only. Auth is assumed connected — it
borrows the `sf` CLI's auto-refreshing token, or `SF_ACCESS_TOKEN` +
`SF_INSTANCE_URL` for headless runs.

## Default run

```bash
python3 scripts/pipeline.py --target-org <alias>
```

Add `--quarter` to scope to opps closing this calendar quarter, and `--target
2500000` to get a coverage ratio against quota.

## How to present the result

1. **Lead with the headline** — total open, weighted, and (if `--target` given)
   **coverage ratio + gap**. Coverage under ~3× is usually the story.
2. **Then the shape** — which stages/months carry the pipeline, and any thin spot.
3. **Discount the fluff** — call out the stale % (no activity in `--stale-days`);
   a big raw number propped up by stale deals isn't real coverage.
4. Keep it a dashboard: totals and tables, not a deal-by-deal readout.

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--quarter` — restrict to opps closing in the current calendar quarter.
- `--where "Type='New Business'"` — extra SOQL filter (scope to a team, type, etc.).
- `--target VALUE` — pipeline goal/quota for the coverage ratio (default off).
- `--min-coverage X` — with `--fail-exit`, go red if coverage falls below X (e.g. 3.0).
- `--stale-days N` — open opp with no activity in N days counts as stale (default 30).
- `--top-owners N` — rows in the by-owner table (default 20).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if coverage < `--min-coverage` (alert-only).
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## Wiring into a daily `/loop`

> Every Monday at 8am, run salesforce-pipeline-snapshot against `snap-prod` for
> the current quarter with a target of 2.5M. Give me total and weighted pipeline,
> coverage vs target, the stage breakdown, and the stale %.

Each iteration runs `python3 scripts/pipeline.py --target-org snap-prod --quarter
--target 2500000`. In a CLI-less cron/CI context, set `SF_ACCESS_TOKEN` +
`SF_INSTANCE_URL`; add `--fail-exit --min-coverage 3` to alert on thin coverage.

## Gotchas

- **This is a snapshot, not a forecast.** It rolls up what's open right now;
  weighted value uses `ExpectedRevenue` when present, else `Amount × Probability`
  (falling back to the stage's default probability). It is not the Forecasting
  module's number.
- **Amounts are shown unformatted by currency** — no symbol. On a multi-currency
  org, `Amount` is each opp's own currency unless the org converts; treat the
  total as approximate there.
- **Stage order** comes from `OpportunityStage.SortOrder` when queryable; if not,
  stages fall back to ordering by value.
- **Stale uses `LastActivityDate`**, a rollup of Tasks/Events — orgs that don't
  log activity in Salesforce will over-report stale. Calibrate `--stale-days`.
- **`--quarter` is calendar quarters (UTC)**, not a custom fiscal year. Use
  `--where` with your own `CloseDate` range for a fiscal quarter.

## Layout

```
salesforce-pipeline-snapshot/
  SKILL.md
  scripts/
    pipeline.py     # entry point: open opps, rollups by stage/month/owner/category, coverage
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
```
