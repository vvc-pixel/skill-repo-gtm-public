---
name: salesforce-forecast-call-prep
description: Week-over-week forecast-call prep for a connected Salesforce org — answers "what do I say on Monday's forecast call?" Totals Closed / Commit / Best Case / Pipeline by ForecastCategoryName for opportunities closing in the current quarter (or a fiscal quarter, next quarter, or custom --period), rebuilds where each deal stood N days ago from OpportunityHistory, and reports what moved into and out of Commit (won, lost, downgraded, slipped, upgraded, new), deals that slipped out of the period, deals moved in, new deals, wins and losses since last week, the biggest amount and category swings, and a per-owner rollup with week-over-week change and optional quota attainment from a CSV. Use whenever the user is preparing for a forecast call, pipeline review, or QBR; asks what changed in the forecast or Commit this week; wants to know which deals slipped, got pulled in, were downgraded, or closed; wants Commit/Best Case/Pipeline totals by rep with attainment vs quota; or wants forecast talking points — even if they don't say "skill" or "SOQL". Also trigger when wiring a weekly forecast digest into a scheduled /loop or cron run.
---

# Salesforce Forecast-Call Prep (week over week)

Answers one question before the forecast call: **what's the number, what
changed since last week, and why?** It compares the period's forecast now
against where every deal stood N days ago, rebuilt from OpportunityHistory.

The work splits the same way the other skills in this repo do:

- **`scripts/forecast.py` does the deterministic part** — category totals now vs
  then, every move into and out of Commit with the reason, slips, moved-in and
  new deals, wins and losses, the biggest changes, and a per-owner rollup with
  quota attainment.
- **You (Claude) do the narration** — turn the tables into talking points: the
  call (Closed + Commit), the week's delta and what drove it, the risks to name
  out loud, and the asks (help needed, deals to pull in, upside in Best Case).

Read-only (SOQL SELECTs). Standard library only. Auth is assumed connected — it
borrows the `sf` CLI's auto-refreshing token, or `SF_ACCESS_TOKEN` +
`SF_INSTANCE_URL` for headless runs.

## Default run

```bash
python3 scripts/forecast.py --target-org <alias>
```

That's the current calendar quarter vs 7 days ago. Use `--period fiscal` to read
the quarter from the org's fiscal `Period` records, and `--quota quotas.csv`
(`owner,quota` rows; owner = User Id or full name) for attainment.

## How to present the result

Write it as **talking points**, not a table dump:

1. **The number** — Closed + Commit now, the WoW delta, and Best Case upside.
   Against quota if `--quota` was given.
2. **What moved and why** — lead with Commit exits that aren't wins (slipped,
   lost, downgraded): name each deal, amount, and the one-line reason. Then
   what came into Commit and the wins.
3. **Risks to call out** — slipped deals still open, big amount drops on deals
   still in the period, owners whose Closed + Commit fell.
4. **Asks / upside** — Best Case deals that could move to Commit, owners furthest
   from quota.
5. A quiet week is three lines: the number, "no Commit changes," the top upside.

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--period SPEC` — `quarter` (default, calendar), `next-quarter`, `fiscal`
  (current fiscal quarter from `Period`), `2026-Q4`, or `2026-10-01:2026-12-31`.
- `--days N` — compare against the state N days ago (default 7).
- `--owner NAME|005…` — only this owner's deals (name fragment or User Id).
- `--where "Type='New Business'"` — extra SOQL filter ANDed in (team, type, …).
- `--quota CSV` — `owner,quota` rows (header optional; `$` and `,` stripped).
- `--list-rows N` — rows per detail table (default 25).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if any Commit deal slipped, was lost or downgraded,
  or any open deal slipped out of the period.
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## Wiring into a weekly `/loop`

> Every Monday at 7am, run salesforce-forecast-call-prep against `snap-prod` for
> the fiscal quarter with `quotas.csv`. Give me talking points for the forecast
> call: the number, what moved in and out of Commit and why, slips, and upside.

Each iteration runs `python3 scripts/forecast.py --target-org snap-prod --period
fiscal --quota quotas.csv`. In a CLI-less cron/CI context, set
`SF_ACCESS_TOKEN` + `SF_INSTANCE_URL`; add `--fail-exit` to go red only when
Commit lost a deal for a reason other than a win.

## Gotchas

- **"N days ago" is rebuilt, not snapshotted.** Each deal's prior state is the
  last `OpportunityHistory` row at or before that moment (history records stage,
  amount, close date and forecast category changes). Deals with no history since
  then are treated as unchanged. If OpportunityHistory isn't queryable, only the
  current totals are shown and the banner notes say so.
- **Forecast categories are mapped.** History stores the API value
  (`Forecast`, `BestCase`, …), mapped to the display names `ForecastCategoryName`
  uses (`Commit`, `Best Case`, …). Custom category labels show as-is.
- **This isn't Collaborative Forecasting.** It rolls up opportunities by their
  own category and owner — no manager adjustments, territories or splits.
- **`Closed` = won** (`ForecastCategoryName = Closed`); lost deals sit in `Omitted`.
- **Owner filter applies to current owner.** A deal reassigned this week counts
  for its new owner in both columns.
- **Quota matching** is by User Id first, then case-insensitive full name; unmatched
  owners are listed under the table.
- **Amounts aren't currency-converted**; on a multi-currency org treat totals as
  approximate.

## Layout

```
salesforce-forecast-call-prep/
  SKILL.md
  scripts/
    forecast.py     # entry point: period totals now vs N days ago, Commit moves, slips, per-owner + quota
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
```
