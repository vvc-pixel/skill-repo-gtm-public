---
name: salesforce-renewal-watch
description: Salesforce renewal-risk watchlist for a connected org — "what renews in the next 90 days and looks unhealthy?" Finds upcoming renewals from open renewal Opportunities (Type like '%Renewal%') and/or Contract EndDates in the horizon, then scores each renewal account's health — open Cases plus high-priority and escalated cases, case-volume trend (last 30 vs prior 30 days), days since last activity on the account, renewal-opp stage vs days-to-close (stage lag, past-due), and renewal amount vs the prior closed-won renewal (downsell) — and ranks the at-risk renewals under a Needs-attention / All-clear banner. Use whenever the user asks about upcoming renewals, renewal risk, churn risk, at-risk customers or accounts, contracts expiring or ending soon, which renewals need attention, a renewal pipeline or renewal forecast sanity check, or a weekly CSM/AM renewal review — even if they don't say "skill" or "SOQL". Also trigger when wiring a renewal-risk check into a scheduled /loop or cron run.
---

# Salesforce Renewal Watch (upcoming renewals, ranked by risk)

Answers one question: **what renews soon, and which of those look unhealthy?**
Renewals come from open renewal **Opportunities** and/or **Contract** end dates —
whichever the org uses; if one is missing, the other carries the report.

- **`scripts/renewals.py` does the deterministic part** — finds renewals in the
  horizon, merges them per account, pulls each account's Cases, last activity,
  and prior closed-won renewal, turns those into named signals with points, and
  ranks renewals by total risk score.
- **You (Claude) do the judgement part** — read the ranked list and the signals,
  decide which renewals genuinely need a save motion this week, and say *why*
  in plain language (e.g. "escalated P1 open, no touch in 75 days, still at
  Prospecting with 20 days left"). The score is a sort key, not a verdict.

Read-only (SOQL SELECTs). Standard library only. Auth is assumed connected — it
borrows the `sf` CLI's auto-refreshing token, or `SF_ACCESS_TOKEN` +
`SF_INSTANCE_URL` for headless runs.

## Default run

```bash
python3 scripts/renewals.py --target-org <alias>
```

Looks 90 days ahead. Add `--owner "Dana Lee"` for one rep/CSM's book, or
`--horizon-days 180` for a longer runway.

## How to present the result

1. **Lead with the banner** — at-risk renewals inside 30 days are the story.
   Name each one with renewal date, amount, and its top two or three signals.
2. **Then the rest of the at-risk list**, nearest renewal first within a similar
   score. Group by the dominant signal when it helps (support-heavy vs gone-quiet
   vs stuck-in-stage vs downsell).
3. **Call out structural gaps** — "contract ending with no open renewal opp"
   means nobody is working it; past-due open renewal opps are slipping.
4. Mention any degraded sources from the notes (e.g. no Contract object) so the
   reader knows what wasn't checked. Keep a healthy run to the banner + one line.

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--horizon-days N` — how far ahead to look for renewals (default 90).
- `--days N` — case-trend window: last N days vs the prior N (default 30).
- `--owner NAME|005…` — only renewals owned by this user (name fragment or Id).
- `--renewal-type PATTERN` — `Opportunity.Type LIKE` pattern (default `%Renewal%`).
- `--where "..."` — extra SOQL filter on the renewal-opp query.
- `--stale-days N` — no account activity in N days is a signal (default 30; 2×N
  scores higher).
- `--risk-score N` — score at/above which a renewal is at-risk (default 4).
- `--fail-within N` — with `--fail-exit`, go red only for at-risk renewals within
  N days (default 30).
- `--list-rows N` — rows per table (default 50).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if an at-risk renewal is within `--fail-within`.
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## Wiring into a daily `/loop`

> Every Monday at 8am, run salesforce-renewal-watch against `snap-prod`. Lead
> with at-risk renewals in the next 30 days and why each is at risk, then the
> rest of the at-risk list for the quarter.

Each iteration runs `python3 scripts/renewals.py --target-org snap-prod`. In a
CLI-less cron/CI context, set `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` and add
`--fail-exit` to go red only when an at-risk renewal is inside 30 days.

## Gotchas

- **Scoring is a heuristic.** Points: escalated open case 3, high-priority open
  cases 2 (3 if ≥3), ≥5 open cases 1, case volume up ≥1.5× (≥3 cases) 2, no
  account activity in `--stale-days` 2 (3 at 2× or never), stage lag or past-due
  renewal opp 3, renewal amount >10% under prior renewal 2, contract ending with
  no renewal opp 2. Tune `--risk-score` to your book.
- **Stage lag** uses probability (the opp's, else the stage default): ≤30 days to
  close needs ≥60%, ≤60 days needs ≥40%. Orgs with unusual probability maps
  should read the stage column, not just the flag.
- **Renewal opps are matched by `Type`**; orgs that mark renewals another way
  (record type, a custom field) should pass `--renewal-type` or `--where`. Open
  renewal opps up to 30 days past CloseDate are included as "past due."
- **Contracts are Activated ones only** (when `StatusCode` exists). Renewal date
  for an account is the earliest of its renewal opp CloseDate / Contract EndDate.
- **High priority** = `Priority` of High / Critical / Urgent / P1 / Sev1. Custom
  priority picklists may need the script's `HIGH_PRIORITY` set adjusted.
- **Last activity is `Account.LastActivityDate`**, a Task/Event rollup — orgs that
  log engagement outside Salesforce will look quieter than they are.
- **Amounts are unformatted by currency** — multi-currency orgs see each opp's
  own currency. Missing objects/fields are detected via describe and noted, not
  fatal.

## Layout

```
salesforce-renewal-watch/
  SKILL.md
  scripts/
    renewals.py     # entry point: renewal opps + contracts, per-account health signals, risk ranking
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
```
