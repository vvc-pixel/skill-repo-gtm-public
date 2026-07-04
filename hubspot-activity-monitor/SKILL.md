---
name: hubspot-activity-monitor
description: Day-over-day HubSpot rep-activity health check across engagement objects (calls, emails, meetings, tasks) for a connected portal. Buckets logged engagements into UTC days, computes team volume day-over-day with a sparkline, ranks each rep's recent vs prior activity, breaks the change down by kind, and flags reps who "went dark" (had activity yesterday, zero today) under a Needs-attention / All-clear banner. Use whenever the user wants to monitor rep or team activity in HubSpot, see who logged calls/emails/meetings/tasks, get a morning sales-activity digest, spot reps who stopped logging, or compare today's activity vs yesterday — even if they don't say "skill". Auth is a private-app token (HUBSPOT_ACCESS_TOKEN). Also trigger when wiring a daily activity digest into a scheduled /loop or cron run.
---

# HubSpot Activity Monitor (rep activity, day over day)

The HubSpot analog of salesforce-activity-monitor. Answers one question every
morning: **is the team's customer-facing activity holding up, and did anyone go
dark?** Reads engagement objects — **calls, emails, meetings, tasks** (notes
optional).

- **`scripts/engagements.py` does the deterministic part** — searches each
  engagement kind over the window, buckets by UTC day, ranks per-rep recent vs
  prior, breaks the change down by kind, and flags reps who **went dark**.
- **You (Claude) do the judgement** — lead with who went dark, then the biggest
  per-rep drops, and (with `--subjects`) theme what the team is working on.

Read-only. Standard library only. Auth is a **private-app token** in
`HUBSPOT_ACCESS_TOKEN` (needs the engagement read scopes:
`sales-email-read`, `crm.objects.contacts.read`, and the objects' read scopes).

## Default run

```bash
export HUBSPOT_ACCESS_TOKEN=pat-...
python3 scripts/engagements.py
```

Compares the most recent UTC day against the prior one. `--days 7` adds sparkline
context; the day-over-day delta still uses the two most recent days.

## How to present the result

1. **Lead with the banner.** If "Needs attention," name the reps who **went dark**
   first (had activity, now zero), then the team volume line if it dropped.
2. **Then per-rep movement**, biggest drops first. A flat/up day is a one-liner.
3. **With `--subjects`**, read the per-rep worksheet and summarize what the team
   is working on — recurring accounts, deal pushes, prospecting bursts.

## Flags

- `--days N` — window (default 2 = true day-over-day; 7/14 add context).
- `--date-field createdate|hs_timestamp` — bucket by when the engagement was
  logged (default) or by its activity timestamp.
- `--kinds call,email,meeting,task` — engagement kinds (add `note` to include
  notes; default is the four active-selling kinds).
- `--dark-threshold N` — a rep "went dark" if prior-day activity ≥ N and recent =
  0 (default 1).
- `--drop-pct P` — flag the run if team volume fell at/below -P%% day over day
  (default 40).
- `--top-reps N` — rows in the per-rep table (default 25).
- `--subjects` / `--max-subjects N` — add the per-rep subject worksheet.
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if anyone went dark or volume dropped.

## Wiring into a daily `/loop`

> Every morning at 8am, run hubspot-activity-monitor. Lead with any rep who went
> dark, then the team's day-over-day activity volume and the biggest per-rep drops.

Each iteration runs `python3 scripts/engagements.py`. Set `HUBSPOT_ACCESS_TOKEN`
in the scheduler env and add `--fail-exit` to go red only when a rep goes dark or
volume drops.

## Gotchas

- **Days are UTC calendar days** — a PST team sees a shifted boundary.
- **"Went dark" is day-over-day, not a trend.** A rep off yesterday and back today
  won't flag; a rep on PTO today *will*. Read it as "who stopped," then apply
  context — widen `--days` before alerting.
- **Logged ≠ done.** `createdate` (default) measures when the engagement was
  *logged* — the cleanest "are they working the CRM" signal. Switch to
  `--date-field hs_timestamp` to bucket by the activity's own time.
- **A kind the token can't read** degrades to a one-line note and is skipped; the
  rest of the report still runs.
- **Email opens/clicks are not engagements** — this counts logged sales emails
  (the `emails` object), not marketing-email events.

## Layout

```
hubspot-activity-monitor/
  SKILL.md
  scripts/
    engagements.py  # entry point: search calls/emails/meetings/tasks, day buckets, went-dark
    hs_common.py    # auth, HTTP+retry, Search API, owners (shared helper)
```
