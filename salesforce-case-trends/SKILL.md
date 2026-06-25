---
name: salesforce-case-trends
description: Day-over-day Salesforce Case analysis that classifies cases by their Description into semantic topics and surfaces which topics are trending. Pulls Cases (the standard Case SObject) over a window, computes day-over-day volume + % delta, shows the biggest structured movers (Type / Reason / Priority / Origin), runs a keyword trend pass, and emits the raw Subject+Description per case so you can group them into real topics and report the risers. Use whenever the user wants to monitor case volume, see what's spiking or trending in support, get a daily/morning case digest, classify or theme cases by description, compare today's cases vs yesterday's, break down case reasons, or spot new/emerging issues — even if they don't say "skill" or "SOQL". Also trigger when wiring a daily case digest into a scheduled /loop or cron run.
---

# Salesforce Case Trends (day over day)

Answers two questions every morning: **is case volume moving, and what are people
writing in about?** Everything here is the standard **Case** SObject.

The work is split on purpose:

- **`scripts/cases.py` does the deterministic part** — pulls Cases, buckets them
  into UTC calendar days, computes day-over-day volume + % delta, finds the
  biggest structured movers (Type / Reason / Priority / Origin), runs a dumb
  keyword pass for rising terms, and dumps the raw **Subject + Description** for
  the recent and prior day.
- **You (Claude) do the semantic part** — read that raw text, group cases into
  coherent **topics by Description**, and report which topics are trending day
  over day. The script's "Trending terms" table is only a hint; trust your read.

Read-only (SOQL SELECTs). Standard library only. Auth is assumed connected — it
borrows the `sf` CLI's auto-refreshing token, or `SF_ACCESS_TOKEN` +
`SF_INSTANCE_URL` for headless runs.

## Default run

```bash
python3 scripts/cases.py --target-org <alias>
```

That compares the most recent UTC day against the prior one. Use `--days 7` (or
`14`) to add a per-day sparkline of context — the day-over-day delta still uses
the two most recent days.

## How to present the result

1. **Lead with the volume line** from the header — direction and % (`▲ +34%`),
   recent vs prior count. If a ⚠️ spike is flagged, say so first.
2. **Then the topics.** Read the *Cases for classification* section, group the
   recent-day cases into ~5–12 topics by what the Description is actually about
   (use Subject when Description is empty). For each topic give **recent vs prior
   count** and a one-line gloss.
3. **Sort topics by day-over-day rise.** Call out **brand-new topics** (0 prior)
   explicitly — those are the emerging issues. Don't bury a small-but-new spike
   under a large-but-flat topic.
4. Keep a quiet day short: the volume line, top 3 topics, done. Don't pad.

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--days N` — window (default 2 = true day-over-day; 7/14 add sparkline context).
- `--date-field CreatedDate|ClosedDate` — bucket by inflow (default) or by
  resolutions (`ClosedDate`, auto-filters `IsClosed = true`).
- `--where "Origin='Web'"` — extra SOQL filter ANDed into the query (e.g. scope
  to a queue, record type, or origin).
- `--top-terms N` — rows in the keyword "Trending terms" hint (default 15).
- `--max-cases N` — cap cases per day in the worksheet (default 60; raise for a
  full read, lower to keep the dump small).
- `--desc-chars N` — truncate each Description in the worksheet (default 280).
- `--spike-pct P` — flag the run as a spike at/above this % rise (default 25).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero on a volume spike (alert-only schedulers).
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## Wiring into a daily `/loop`

> Every morning at 8am, run salesforce-case-trends against the `snap-prod` org.
> Give me the day-over-day volume change, then the top trending topics classified
> from the Descriptions — biggest risers and any brand-new issue first.

Each iteration runs `python3 scripts/cases.py --target-org snap-prod`. In a
CLI-less cron/CI context, set `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` and add
`--fail-exit` to go red only when volume spikes.

## Gotchas

- **Days are UTC calendar days.** A team in PST will see their "day" boundary
  shifted; for now that's a known, stated simplification.
- **Empty Descriptions are common** (Phone/Email-origin cases often have only a
  Subject). The worksheet falls back to Subject; classify on whatever text exists.
- **The keyword pass is intentionally dumb** — it finds rising words, not meaning,
  and bigrams can be noisy. It exists to point you at candidates, not to replace
  the semantic classification.
- **Large orgs:** a wide `--days` on a high-volume org returns a lot of cases.
  The worksheet dump is capped by `--max-cases` per day, but the SOQL still scans
  the full window — narrow with `--where` if needed.
- Only the two most recent days with data are compared. If the org had no cases
  yesterday, "prior" is 0 and the delta reads as +100%.

## Layout

```
salesforce-case-trends/
  SKILL.md
  scripts/
    cases.py        # entry point: query, day buckets, deltas, movers, worksheet
    topics.py       # stdlib keyword/trending pass over Subject+Description
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
```
