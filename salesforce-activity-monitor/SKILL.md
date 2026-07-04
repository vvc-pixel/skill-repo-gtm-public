---
name: salesforce-activity-monitor
description: Day-over-day Salesforce rep-activity health check across the standard Task and Event SObjects for a connected org. Buckets logged activity (calls, emails, meetings, tasks) into UTC days, computes team volume day-over-day with a per-day sparkline, ranks each rep's recent vs prior activity, breaks down the change by activity kind, and — most importantly — flags reps who "went dark" (had activity yesterday, zero today) under a Needs-attention / All-clear banner. Use whenever the user wants to monitor rep or team activity, see who logged calls/emails/meetings, get a morning sales-activity digest, spot reps who stopped logging, compare today's activity vs yesterday, or track customer-facing engagement volume — even if they don't say "skill" or "SOQL". Also trigger when wiring a daily activity digest into a scheduled /loop or cron run.
---

# Salesforce Activity Monitor (rep activity, day over day)

Answers one question every morning: **is the team's customer-facing activity
holding up, and did anyone go dark?** Everything here is the standard **Task** and
**Event** SObjects (calls, emails, meetings, to-dos).

The work splits the same way the other skills in this repo do:

- **`scripts/activity.py` does the deterministic part** — pulls Tasks + Events
  over a window, buckets them into UTC calendar days, computes team volume
  day-over-day, ranks per-rep recent vs prior, breaks the change down by activity
  kind (Call / Email / Meeting / Task), and flags reps who **went dark**.
- **You (Claude) do the judgement part** — read the banner and the per-rep table,
  lead with who went dark, and (with `--subjects`) theme what the team is actually
  working on from the raw activity subjects.

Read-only (SOQL SELECTs). Standard library only. Auth is assumed connected — it
borrows the `sf` CLI's auto-refreshing token, or `SF_ACCESS_TOKEN` +
`SF_INSTANCE_URL` for headless runs.

## Default run

```bash
python3 scripts/activity.py --target-org <alias>
```

That compares the most recent UTC day against the prior one. Use `--days 7` (or
`14`) to add a per-day sparkline of context — the day-over-day delta still uses
the two most recent days.

## How to present the result

1. **Lead with the banner.** If it says "Needs attention," name the reps who
   **went dark** first (had activity, now zero) — that's the actionable signal —
   then the team volume line if it dropped.
2. **Then per-rep movement**, biggest drops first. A flat or up day for a busy
   team is a one-liner; don't pad it.
3. **With `--subjects`**, read the per-rep subject worksheet and summarize what
   the team is working on — recurring accounts, deal pushes, prospecting bursts.
4. Keep a healthy day short: the banner, the volume line, done.

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--days N` — window (default 2 = true day-over-day; 7/14 add sparkline context).
- `--date-field CreatedDate|ActivityDate` — bucket by when the record was created
  (default = when the rep logged it) or by `ActivityDate` (the due/logged date).
- `--kinds task,event` — which objects to include (default both).
- `--where "Owner.UserRole.Name='AE West'"` — extra SOQL filter ANDed into both
  queries (scope to a team, role, or owner).
- `--dark-threshold N` — a rep "went dark" if prior-day activity ≥ N and recent =
  0 (default 1).
- `--drop-pct P` — flag the run if team volume fell at/below -P%% day over day
  (default 40).
- `--top-reps N` — rows in the per-rep table (default 25).
- `--subjects` / `--max-subjects N` — add the per-rep subject worksheet (default
  12 subjects/rep) for theming what reps are working on.
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if anyone went dark or volume dropped (alert-only
  schedulers).
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## Wiring into a daily `/loop`

> Every morning at 8am, run salesforce-activity-monitor against the `snap-prod`
> org. Lead with any rep who went dark, then the team's day-over-day activity
> volume and the biggest per-rep drops.

Each iteration runs `python3 scripts/activity.py --target-org snap-prod`. In a
CLI-less cron/CI context, set `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` and add
`--fail-exit` to go red only when a rep goes dark or volume drops.

## Gotchas

- **Days are UTC calendar days.** A team in PST sees its "day" boundary shifted;
  for now that's a known, stated simplification (shared with case-trends).
- **"Went dark" is day-over-day, not a trend.** A rep who was off yesterday and is
  back today won't flag; a rep on PTO today *will*. Read it as "who stopped," then
  apply context — widen with `--days` if you want a fuller picture before alerting.
- **Activity kind is best-effort.** It uses `TaskSubtype` (Call/Email/…) when the
  org populates it, falling back to `Type`, then a generic "Task"; Events are all
  "Meeting." Orgs that don't use these fields will see most activity as "Task."
- **Logged ≠ done.** `CreatedDate` (default) measures when the rep *logged* the
  activity, which is the cleanest "are they working the CRM" signal. Switch to
  `--date-field ActivityDate` to bucket by the activity's own date instead.
- **Field availability is auto-detected** — the script describes Task/Event and
  only selects fields the running user can see, so a trimmed profile degrades
  rather than erroring.

## Layout

```
salesforce-activity-monitor/
  SKILL.md
  scripts/
    activity.py     # entry point: query Tasks+Events, day buckets, per-rep, went-dark
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
```
