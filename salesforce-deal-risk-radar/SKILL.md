---
name: salesforce-deal-risk-radar
description: Deal-risk radar for a connected Salesforce org — answers "which of my open deals are quietly dying?" Scores every open Opportunity on the signals that precede a slip or loss — no Task/Event activity in N days (LastActivityDate), close date pushed out 2+ times (OpportunityFieldHistory on CloseDate, falling back to OpportunityHistory snapshots), stuck in the current stage longer than the org's median time-in-stage (computed from OpportunityHistory), close date already in the past while still open, and amount shrinking from its peak — then ranks the at-risk deals High / Medium / Low with the reasons per deal, grouped by owner, under a Needs-attention / All-clear banner. Use whenever the user asks which deals are at risk, stalled, slipping, going dark, stuck in stage, pushed repeatedly, past due, or shrinking; wants a deal-risk or pipeline-health review for a rep or team; wants to know what to chase before a pipeline review or 1:1; or wants a risk-ranked list of open opportunities — even if they don't say "skill" or "SOQL". Also trigger when wiring a daily or weekly at-risk-deal alert into a scheduled /loop or cron run.
---

# Salesforce Deal-Risk Radar (which open deals are quietly dying)

Answers one question: **which open deals are slipping away without anyone
saying so?** Every open Opportunity is scored on five risk signals; the ones that
trip show up ranked, with the reasons spelled out, grouped by owner.

The work splits the same way the other skills in this repo do:

- **`scripts/risk.py` does the deterministic part** — pulls open opps, reads
  close-date and amount history (field history when tracked, OpportunityHistory
  snapshots otherwise), computes the org's median days-in-stage from completed
  stage stints, scores each deal and maps the score to a tier.
- **You (Claude) do the judgement part** — read the reasons, say which deals are
  worth a rescue call, which need re-qualifying (pushed 3×, shrinking, silent),
  and which should come out of the forecast. Group the advice by owner.

Read-only (describe + SOQL SELECTs). Standard library only. Auth is assumed
connected — it borrows the `sf` CLI's auto-refreshing token, or
`SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` for headless runs.

## Default run

```bash
python3 scripts/risk.py --target-org <alias>
```

Scope it to one rep with `--owner "Dana Reyes"` (or a User Id) and drop the
small stuff with `--min-amount 25000`.

## How to present the result

1. **Lead with the banner** — how many High-risk deals and the value at stake,
   then name the riskiest deal and why.
2. **Then by owner**, biggest High-risk value first. For each deal, turn the
   reasons into an action: "silent 40d + past due → get a meeting or close it
   out"; "pushed 3× → re-qualify the timeline"; "amount down 30% → check scope".
3. **Pattern-spot** across deals — one rep with everything stale, one stage
   where deals pile up (the stage-median table), a quarter-end cluster of past-due
   close dates.
4. Note any signal the banner notes say was unavailable (no field history, no
   stage medians) so the user knows what the score is missing.
5. A clean run is one line: no High-risk deals, N medium — done.

## Scoring

| Signal | Points | Trips when |
|---|---:|---|
| Past due | 3 | `CloseDate` < today while still open |
| Pushed | 2 (+1 per extra push, max +2) | close date pushed later ≥ `--push-threshold` times in `--days` |
| Gone quiet | 2 (+1 at 2× stale, or never logged) | `LastActivityDate` ≥ `--stale-days` ago |
| Stuck in stage | 2 | days in current stage > org median × `--stuck-factor` |
| Shrinking | 1 (+1 if ≥ 25%) | `Amount` ≥ `--amount-drop-pct` below its peak in `--days` |

**High ≥ 5, Medium 3–4, Low 1–2.**

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--owner NAME|005…` — only this owner's deals (name fragment or User Id).
- `--min-amount N` — ignore opps below this Amount.
- `--where "Type='New Business'"` — extra SOQL filter ANDed in.
- `--stale-days N` — no activity in N days = gone quiet (default 14).
- `--days N` — history window for pushes, amount drops and stage medians (default 365).
- `--push-threshold N` — pushes that count as a signal (default 2).
- `--stuck-factor X` — stuck if time in stage > median × X (default 1.5).
- `--amount-drop-pct P` — minimum drop from peak to flag (default 10).
- `--list-rows N` — rows in the top-risk table and per owner (default 25).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if any High-risk deal exists (alert-only schedulers).
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## Wiring into a daily `/loop`

> Every weekday at 8am, run salesforce-deal-risk-radar against `snap-prod` for
> deals over 25k. Lead with the high-risk deals and why, grouped by owner, and
> tell me which ones to chase today.

Each iteration runs `python3 scripts/risk.py --target-org snap-prod --min-amount
25000`. In a CLI-less cron/CI context, set `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL`
and add `--fail-exit` to go red only when a High-risk deal exists.

## Gotchas

- **Field history is optional.** If CloseDate/Amount field-history tracking is
  off, there are no `OpportunityFieldHistory` rows and the script falls back to
  consecutive `OpportunityHistory` snapshots (which Salesforce always keeps for
  stage/amount/close-date changes). The banner notes say which source was used.
- **"Gone quiet" uses `LastActivityDate`**, a rollup of Tasks/Events. Orgs that
  log email/calls outside Salesforce will over-report it — calibrate
  `--stale-days`, or pair this with salesforce-activity-monitor.
- **Stage medians need data.** A stage needs 5+ completed stints in `--days` to get
  a median; stages without one never trip "stuck." The first history row of an
  opp opens its first stint, so very old opps whose history predates the window
  start mid-stint. Time in stage uses `LastStageChangeDate` when the org exposes
  it, else the history run, else `CreatedDate`.
- **The stuck default is 1.5× median**, not 1× — at exactly the median, half of all
  deals would flag. Use `--stuck-factor 1` for the strict reading.
- **Amounts are unformatted and not currency-converted**; on a multi-currency org
  treat the totals as approximate.
- **Large orgs:** the median baseline reads all OpportunityHistory rows in the
  window. Shorten `--days` if a run is slow.

## Layout

```
salesforce-deal-risk-radar/
  SKILL.md
  scripts/
    risk.py         # entry point: open opps, history signals, stage medians, scoring, by-owner report
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
```
