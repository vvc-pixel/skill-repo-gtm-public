---
name: salesforce-rep-scorecard
description: Salesforce per-rep sales scorecard for managers — one row per Opportunity owner over the last N days (default 30) versus the prior equal period, covering activities logged (Tasks + Events), pipeline created (count + amount), closed-won count and amount, win rate (won / (won + lost)), average sales cycle (created → close on won deals), average deal size, and stale open opportunities, with deltas on every metric. Flags reps materially below the team median and leads with anyone who logged zero activity under a Needs-attention / All-clear banner. Use whenever the user wants a rep scorecard, sales leaderboard, team performance review, rep productivity or quota-attainment-style comparison, win rates by rep, sales-cycle length by rep, who is underperforming or behind the team, a 1:1 prep sheet, or a monthly/weekly manager rollup — even if they don't say "skill" or "SOQL". Filter by role or a single rep. Also trigger when wiring a weekly rep scorecard into a scheduled /loop or cron run.
---

# Salesforce Rep Scorecard (per rep, this period vs last)

The manager's view: **how is each rep doing this period versus last, and who is
falling behind the team?** Reps are Opportunity owners (active Users).

- **`scripts/scorecard.py` does the deterministic part** — pulls opps created,
  closed, and open, plus Task/Event counts per owner for both periods; computes
  every metric and its delta; takes the team median over reps with enough volume;
  flags reps materially below median and reps with zero activity.
- **You (Claude) do the judgement part** — read the scorecard like a sales
  manager: separate "low activity *and* low output" (a real concern) from "fewer
  but bigger deals" or "ramping rep," and suggest what to dig into in a 1:1.

Read-only (SOQL SELECTs). Standard library only. Auth is assumed connected — it
borrows the `sf` CLI's auto-refreshing token, or `SF_ACCESS_TOKEN` +
`SF_INSTANCE_URL` for headless runs.

## Default run

```bash
python3 scripts/scorecard.py --target-org <alias>
```

Last 30 days vs the 30 before. `--days 90` for a quarter view; `--role "AE West"`
to scope to one team.

## How to present the result

1. **Lead with the banner** — reps with **zero activity** first (name them, plus
   their open/stale opp load), then reps materially below median and on which
   metrics.
2. **Then the team line** — activities, pipeline created, won, win rate, each
   with its delta. Say whether the team as a whole is up or down.
3. **Then notable movers** from the scorecard — biggest wins, win-rate swings,
   cycle-time changes. Don't narrate every cell.
4. Treat `(low vol)` reps as context, not a ranking — too few opps to benchmark.

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--days N` — period length; compared against the prior N days (default 30).
- `--role TEXT` — only reps whose `UserRole.Name` contains TEXT.
- `--owner NAME|005…` — only one rep (name fragment or User Id).
- `--min-opps N` — reps owning fewer opps (open + created/closed in period) are
  shown but excluded from medians and below-median flags (default 3).
- `--below-pct P` — "materially below" = at least P% under the team median
  (default 50).
- `--stale-days N` — open opp with no activity in N days is stale (default 30).
- `--where "Type='New Business'"` — extra SOQL filter on Opportunity queries.
- `--list-rows N` — max reps in the scorecard table (default 50).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if any rep in scope logged zero activity.
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## Wiring into a daily `/loop`

> Every Monday at 8am, run salesforce-rep-scorecard against `snap-prod` for the
> last 7 days. Lead with any rep who logged no activity, then anyone well below
> the team median, then the team totals vs the prior week.

Each iteration runs `python3 scripts/scorecard.py --target-org snap-prod --days 7`.
In a CLI-less cron/CI context, set `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` and add
`--fail-exit` to go red only when a rep logged zero activity.

## Gotchas

- **Reps = active owners of opportunities** (open, or created/closed in either
  period). SDRs who don't own opps won't appear; inactive users are excluded and
  counted in a note.
- **Periods are rolling**, not calendar months: created/activity use timestamps,
  closed opps use `CloseDate` (a date). Prior period is the equal-length window
  immediately before.
- **Win rate counts opps closed in the period**, not opps created in it. Cycle is
  `CreatedDate → CloseDate` on closed-won only.
- **Activities = Tasks + Events created** by the owner (when logged, not due
  date). Orgs that log engagement outside Salesforce will under-report; if Task
  or Event isn't queryable it's noted and the zero-activity check is disabled
  only when neither works.
- **Medians are over benchmarked reps only** (`--min-opps`). With very small
  teams, a median flag is noisy — read it with context.
- **Stale open uses `LastActivityDate`** (Task/Event rollup) and is a point-in-time
  count, not period-compared. Amounts are unformatted by currency.

## Layout

```
salesforce-rep-scorecard/
  SKILL.md
  scripts/
    scorecard.py    # entry point: per-rep metrics both periods, deltas, team medians, flags
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
```
