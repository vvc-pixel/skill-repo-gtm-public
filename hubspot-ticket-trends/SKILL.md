---
name: hubspot-ticket-trends
description: Day-over-day HubSpot Ticket analysis for a connected portal that classifies tickets by their subject and content into semantic topics and surfaces which are trending. Pulls Tickets over a window, computes day-over-day volume + % delta with a sparkline, shows the biggest structured movers (pipeline stage / priority / source), runs a keyword trend pass, and emits the raw subject + content per ticket so you can group them into real topics and report the risers. Use whenever the user wants to monitor HubSpot ticket volume, see what's spiking or trending in support, get a daily/morning ticket digest, classify or theme tickets, compare today's tickets vs yesterday's, or spot new/emerging issues — even if they don't say "skill". Auth is a private-app token (HUBSPOT_ACCESS_TOKEN). Also trigger when wiring a daily ticket digest into a scheduled /loop or cron run.
---

# HubSpot Ticket Trends (day over day)

The HubSpot analog of salesforce-case-trends. Answers two questions every
morning: **is ticket volume moving, and what are people writing in about?**

- **`scripts/tickets.py` does the deterministic part** — pulls Tickets, buckets
  them into UTC days, computes day-over-day volume + % delta, finds the biggest
  structured movers (pipeline stage / priority / source), runs a keyword pass for
  rising terms, and dumps the raw **subject + content** for the recent and prior
  day.
- **You (Claude) do the semantic part** — read that raw text, group tickets into
  coherent **topics**, and report which are trending day over day. The "Trending
  terms" table is only a hint; trust your read.

Read-only. Standard library only. Auth is a **private-app token** in
`HUBSPOT_ACCESS_TOKEN` (needs `crm.objects.tickets.read`).

## Default run

```bash
export HUBSPOT_ACCESS_TOKEN=pat-...
python3 scripts/tickets.py
```

Compares the most recent UTC day against the prior one. `--days 7` (or `14`) adds
a per-day sparkline; the day-over-day delta still uses the two most recent days.

## How to present the result

1. **Lead with the volume line** — direction and % (`▲ +34%`), recent vs prior.
   If a ⚠️ spike is flagged, say so first.
2. **Then the topics.** Read the *Tickets for classification* section, group the
   recent-day tickets into ~5–12 topics by what the content is about (use subject
   when content is empty). For each give **recent vs prior count** and a gloss.
3. **Sort topics by day-over-day rise.** Call out **brand-new topics** (0 prior)
   explicitly — those are the emerging issues.
4. Keep a quiet day short: volume line, top 3 topics, done.

## Flags

- `--days N` — window (default 2 = true day-over-day; 7/14 add sparkline context).
- `--date-field createdate|hs_lastmodifieddate` — bucket by inflow (default) or by
  last modification.
- `--pipeline ID` — restrict to a single ticket pipeline (default all).
- `--top-terms N` — rows in the keyword "Trending terms" hint (default 15).
- `--max-tickets N` — cap tickets per day in the worksheet (default 60).
- `--desc-chars N` — truncate each content field in the worksheet (default 280).
- `--spike-pct P` — flag the run as a spike at/above this % rise (default 25).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero on a volume spike (alert-only schedulers).

## Wiring into a daily `/loop`

> Every morning at 8am, run hubspot-ticket-trends. Give me the day-over-day volume
> change, then the top trending topics classified from the ticket content —
> biggest risers and any brand-new issue first.

Each iteration runs `python3 scripts/tickets.py`. Set `HUBSPOT_ACCESS_TOKEN` in
the scheduler env and add `--fail-exit` to go red only when volume spikes.

## Gotchas

- **Days are UTC calendar days** — a PST team sees a shifted boundary.
- **Empty content is common** (tickets created by email/form may carry only a
  subject). The worksheet falls back to subject; classify on whatever text exists.
- **The keyword pass is intentionally dumb** — it finds rising words, not meaning;
  it points you at candidates, it doesn't replace the semantic classification.
- **Stage ids are resolved to labels** from the ticket pipelines; a stage on a
  pipeline the token can't see falls back to the raw id.
- **The 10,000-record search cap** applies to very high-volume portals; narrow
  with `--pipeline` or a shorter `--days`.

## Layout

```
hubspot-ticket-trends/
  SKILL.md
  scripts/
    tickets.py      # entry point: search, day buckets, movers, worksheet
    topics.py       # stdlib keyword/trending pass over subject+content (shared with case-trends)
    hs_common.py    # auth, HTTP+retry, Search API, owners, pipelines (shared helper)
```
