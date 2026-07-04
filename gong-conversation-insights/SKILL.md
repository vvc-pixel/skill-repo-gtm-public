---
name: gong-conversation-insights
description: Conversation insights from the Gong-for-Salesforce managed package on a connected org. Gong syncs call/conversation records into Salesforce as managed-package objects (namespace Gong__, e.g. Gong__Gong_Call__c); this skill discovers the call object and its fields at runtime (title, call time, duration, owner, Account/Opportunity links — which drift across package versions), then reports call volume day-over-day, who's getting customer talk time per rep, what share of calls are tied to an Opportunity, the longest calls, and a worksheet of call titles to theme what customers are talking about. Use whenever the user wants to analyze Gong calls/conversations synced into Salesforce, see who's spending time on customer calls, get call volume and talk-time trends, find which calls tie to pipeline, theme what's coming up on calls, or get a morning Gong digest — even if they don't say "skill" or name the object. Also handles discovery (--list-objects) and other managed-package namespaces (--namespace). Trigger when wiring a Gong digest into a scheduled /loop or cron run.
---

# Gong Conversation Insights (managed package, in Salesforce)

Gong installs as a **managed package** that syncs call/conversation records into
Salesforce. Because the object and field API names (`Gong__Gong_Call__c`,
`Gong__Call_Start__c`, …) drift across package versions and editions, this skill
**discovers them at runtime** instead of hardcoding — then runs the same
day-over-day analysis the other skills in this repo use.

- **`scripts/gong.py` does the deterministic part** — finds the call object in the
  `Gong__` namespace, describes it, heuristically maps the fields that matter
  (title, call time, duration, owner, Account/Opportunity links), then buckets
  calls into UTC days and reports volume, per-rep talk time, pipeline linkage, and
  the longest calls.
- **You (Claude) do the semantic part** — read the **call-title worksheet** and
  group titles into the themes customers are actually raising (pricing,
  onboarding, renewals, competitors, a specific product), calling out what's
  rising vs the prior day. The structured tables are context; the themes are the
  point.

Read-only (describe + SOQL SELECTs). Standard library only. Auth is assumed
connected — `sf` CLI auto-refreshing token, or `SF_ACCESS_TOKEN` +
`SF_INSTANCE_URL` for headless runs.

## Default run

```bash
python3 scripts/gong.py --target-org <alias>
```

First time on a new org, confirm discovery worked: the header line names the call
object it chose and which fields it mapped (date, title, duration). If it picked
the wrong object, pin it with `--call-object Gong__Gong_Call__c`.

## How to present the result

1. **Lead with volume + talk time** day over day (the header line), and **who's on
   calls** — reps getting the most customer time.
2. **Then the themes.** Read the title worksheet, group recent-day calls into the
   topics customers are raising, and call out brand-new or rising themes vs prior.
3. **Pipeline linkage** is the quiet signal — a low "% tied to an Opportunity"
   means reps are having conversations the CRM can't see. Mention it if it's low.
4. Keep a quiet day short: volume line, top reps, top themes, done.

## Discovery & flags

- `--list-objects` — list every object in the namespace and exit (use this first
  if you're unsure what Gong installed).
- `--namespace Gong` — managed-package prefix (default `Gong`). If no `Gong__`
  objects exist, the script prints which namespaces *are* present so you can
  re-run with the right one.
- `--call-object API_NAME` — skip discovery and use a specific object.
- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--days N` — window (default 2 = true day-over-day; 7/14 add a sparkline).
- `--top-reps N` — rows in the per-rep table (default 25).
- `--max-titles N` — call titles per day in the worksheet (default 60).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## Wiring into a daily `/loop`

> Every morning at 8am, run gong-conversation-insights against the `snap-prod`
> org. Give me call volume and talk time day over day, who was on the most calls,
> and the themes customers raised — classified from the call titles, risers first.

Each iteration runs `python3 scripts/gong.py --target-org snap-prod`. In a
CLI-less cron/CI context, set `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL`.

## Gotchas

- **This reads Gong data *as synced into Salesforce*, not the Gong API.** Coverage
  is whatever the managed package writes — typically call metadata (title, time,
  duration, participants, links), not full transcripts. Transcript-level analysis
  needs Gong's own API, which is out of scope here.
- **Field mapping is heuristic.** Duration unit (seconds vs minutes) is inferred
  from the field name and defaults to seconds; if talk-time numbers look off,
  check the field the header reports and adjust. Title falls back to `Name`, and
  the date field falls back to `CreatedDate` if no call-time field is found.
- **Account/Opportunity linkage is presence-only** — it counts non-null reference
  fields rather than resolving names, to avoid guessing managed-package
  relationship names across versions.
- **Days are UTC calendar days** (shared simplification with the other skills); a
  team in PST sees a shifted boundary.
- **Object pick can be wrong** on orgs with many Gong objects — the header tells
  you what it chose; `--list-objects` then `--call-object` pins it deterministically.

## Layout

```
gong-conversation-insights/
  SKILL.md
  scripts/
    gong.py         # entry point: discover namespace+object, map fields, day-over-day report
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
```
