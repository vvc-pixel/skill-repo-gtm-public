---
name: salesforce-automation-monitor
description: Run a daily morning health check across Salesforce backend automation for a connected org — Bulk API v2 jobs (ingest/query), scheduled/batch/queueable/future Apex (AsyncApexJob outcomes + CronTrigger schedule health), and Platform Events (publish capacity + subscriber lag). Produces one consolidated report that leads with failures and a Needs-attention / All-clear banner. Use this skill whenever the user wants to monitor, audit, or get a morning/daily report on Salesforce data loads, bulk jobs, batch/scheduled Apex, async jobs, cron jobs that should have fired, or platform-event publish volume/subscriber health — even if they don't say "skill" or name the API. Also trigger when wiring this into a scheduled /loop or cron run. Supersedes salesforce-bulk-job-monitor (run with --sources bulk for the old bulk-only behavior).
---

# Salesforce Automation Monitor

A single morning health check across three backend-automation surfaces. Each is a
separate **collector** because the data sources differ; the orchestrator
(`scripts/monitor.py`) runs the ones you ask for and merges them under one
**Needs attention / All clear** banner, failures first.

| Source | What it reads | "Failure" means |
|---|---|---|
| `bulk` | Bulk API v2 jobs REST (`/jobs/ingest`, `/jobs/query`) | job `Failed`/`Aborted`, or `JobComplete` with failed rows. Default = states + counts; `--bulk-results` adds per-record failed + successful results (error samples, verified succeeded/created/updated/failed) |
| `apex` | SOQL on `AsyncApexJob` + `CronTrigger` | job `Failed`/`Aborted` or `NumberOfErrors > 0`; **or** a schedule in ERROR/overdue that should have fired and didn't |
| `events` | `/limits` platform-event keys + `EventBusSubscriber` | publish capacity near the cap; subscriber lagging or retrying |

Auth is assumed connected. The script borrows credentials from the `sf` CLI
(auto-refreshing token, so a daily run never expires) or from `SF_ACCESS_TOKEN`
+ `SF_INSTANCE_URL`. Standard library only; read-only (GETs and SOQL SELECTs).

## Default run

```bash
python3 scripts/monitor.py --target-org <alias> --hours 24
```

Print the markdown it returns. **If the banner says "Needs attention," lead your
reply with the flagged items** — failing objects/classes and their dominant error,
plus any schedule that didn't fire (the silent, dangerous case). If "All clear,"
say so in one line; don't pad it.

## Flags

- `--sources bulk,apex,events` — pick collectors (default all). `--sources bulk`
  reproduces the old bulk-only monitor.
- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--hours N` — window (e.g. `48` after a long weekend, `2` for a spot check).
- `--kinds ingest` — bulk only: restrict job kinds (default `ingest,query`).
- `--bulk-results` — bulk only: download per-record failed + successful results for
  each terminal ingest job (error samples + verified succeeded/created/updated/failed
  counts). **Expensive** — the success CSV can be as large as the job — so it's
  off by default; turn it on for a record-level audit, not the daily run.
- `--event-threshold-pct 80` — events: flag publish capacity at/above this %% used.
- `--fail-exit` — exit non-zero when anything is flagged (alert-only schedulers).
- `--html PATH` / `--out PATH` — also write a dark-themed HTML / markdown file.
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## Wiring into a daily `/loop`

> Every morning at 8am, run the salesforce-automation-monitor skill against the
> `snap-prod` org for the last 24h. If anything is flagged, give me the failing
> jobs/classes, the top errors, and any schedule that didn't fire — at the top.
> Otherwise just say all clear.

Each iteration runs `python3 scripts/monitor.py --target-org snap-prod --hours 24`.
In a CLI-less cron/CI context, set `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` and add
`--fail-exit` so the job goes red only on problems.

## What this honestly can't see (this org has no Event Monitoring)

- **Platform-event delivery failures** are not a queryable object on a standard
  org. The `events` collector watches publish *capacity* (nearing the cap is the
  real publish-side failure signal, since over-cap publishes are rejected) and
  best-effort `EventBusSubscriber` lag/retries. If the org/version rejects that
  query it's skipped cleanly.
- **Subscriber-side trigger/Flow failures** on events don't surface in `events`;
  they run as Apex/Flow and show up in the **`apex`** section instead. A true
  delivery-failure view would require Event Monitoring/Shield.

## Gotchas

- Bulk: the list view omits record counts, so each in-window job gets a detail
  call for accurate processed/failed numbers. A `Failed` ingest job that died
  before processing rows (bad CSV/schema) legitimately has an empty
  `failedResults` — the state alone is the signal.
- Bulk `--bulk-results`: this downloads the full result CSVs per terminal ingest
  job. `successfulResults` has one row per successfully processed record, so on a
  multi-million-row load it's a large transfer — keep it for on-demand audits,
  not the every-morning loop. Query jobs have no failed/successful result sets
  (their output *is* the query results); they're noted and skipped in deep mode.
- Apex: `CronTrigger` is the only way to catch a job that *should have fired and
  didn't*. ERROR/DELETED/BLOCKED states and overdue WAITING schedules are flagged.
- A collector that errors (perms, edition) degrades to a one-line note in its own
  section and counts as one flagged item — it never kills the rest of the report.

## Layout

```
salesforce-automation-monitor/
  SKILL.md
  scripts/
    monitor.py          # entry point / orchestrator
    sf_common.py        # auth, HTTP, version detect, SOQL pagination
    collect_bulk.py     # Bulk API v2 ingest + query
    collect_apex.py     # AsyncApexJob + CronTrigger
    collect_events.py   # /limits + EventBusSubscriber
```
