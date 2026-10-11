---
name: hubspot-lead-funnel-leakage
description: HubSpot lead-funnel leakage report for a connected portal — answers "where do leads stall?" using the contact lifecyclestage property-change history. Counts contacts entering each lifecycle stage (subscriber → lead → MQL → SQL → opportunity → customer) this period vs the prior period, stage-to-stage conversion rates, median time in each stage and how many are stuck there, and MQLs not worked within an SLA (no owner assigned, or no sales activity / last-contacted since becoming MQL), with a breakdown by original source (hs_analytics_source). Leads with unworked MQLs under a Needs-attention / All-clear banner and names the leakiest stage. Use whenever the user asks about funnel conversion, lifecycle stage conversion rates, MQL to SQL rate, lead velocity, where leads drop off or get stuck, MQL follow-up or speed-to-lead SLA, which lead sources convert, or wants a weekly marketing funnel review — even if they don't say "skill". Auth is a private-app token (HUBSPOT_ACCESS_TOKEN). Also trigger when wiring a recurring MQL-SLA or funnel check into a scheduled /loop or cron run.
---

# HubSpot Lead Funnel Leakage (lifecycle conversion + MQL SLA)

Answers **where do leads stall, and are MQLs being worked?** HubSpot records
per-property change history, so like hubspot-deal-movement this reads lifecycle
**transitions** — when each contact entered each stage — rather than a snapshot of
where they are now.

- **`scripts/funnel.py` does the deterministic part** — finds contacts that
  entered any lifecycle stage in the last two periods, batch-reads their
  `lifecyclestage` history, and computes stage entries (this period vs prior),
  next-stage and any-later-stage conversion per cohort, median days in stage,
  contacts stuck in stage, the unworked-MQL list against `--sla-hours`, and a
  by-source split.
- **You (Claude) do the judgement part** — lead with the unworked MQLs (who owns
  them, how late), then explain the leakiest stage and whether it's a volume
  problem (fewer entering) or a conversion problem (fewer passing through), and
  which sources feed the funnel vs just the top of it.

Read-only. Standard library only. Auth is a **private-app token** in
`HUBSPOT_ACCESS_TOKEN` (Settings → Integrations → Private Apps) with scopes
`crm.objects.contacts.read`, `crm.schemas.contacts.read` (lifecycle stage labels /
custom stages) and `crm.objects.owners.read` (owner names). Missing the latter two
degrades to default stages / owner ids with a note.

## Default run

```bash
export HUBSPOT_ACCESS_TOKEN=pat-...   # once per shell / in the scheduler env
python3 scripts/funnel.py
```

Compares the last 30 days against the 30 before, with a 24-hour MQL SLA. Use
`--days 7 --sla-hours 4` for a weekly speed-to-lead check, `--days 90` for a
quarterly funnel review.

## How to present the result

1. **Lead with the banner.** If "Needs attention," give the unworked-MQL count and
   name the worst cases from the table — unowned MQLs first (nobody will ever pick
   those up), then owned-but-untouched, oldest first.
2. **Then the leak** — the banner names the stage with the lowest pass-through.
   Use the funnel table to say whether it's volume (Entered vs Prior) or conversion
   (→ any later), and how long contacts sit there (median days / still in stage).
3. **Then sources** — which `hs_analytics_source` values produce MQLs that convert
   vs ones that inflate the top of the funnel.
4. Keep a healthy run short: the banner, the leak line, and the funnel table.

## Flags

- `--days N` — period length; compared with the prior period of equal length
  (default 30).
- `--sla-hours H` — an MQL must have an owner and a sales touch within H hours of
  becoming MQL (default 24).
- `--max-contacts N` — cap contacts per stage search (HubSpot search hard-caps at
  10,000).
- `--list-rows N` — rows in the unworked-MQL list (default 25).
- `--top-sources N` — rows in the by-source table (default 12).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if any MQL is unworked beyond `--sla-hours`
  (alert-only schedulers).

## Wiring into a daily `/loop`

> Every weekday at 9am, run hubspot-lead-funnel-leakage with a 7-day window and a
> 4-hour SLA. List any MQL that's past SLA with no owner or no sales touch, then
> tell me which stage is leaking most this week.

Each iteration runs `python3 scripts/funnel.py --days 7 --sla-hours 4`. Set
`HUBSPOT_ACCESS_TOKEN` in the scheduler environment and add `--fail-exit` to go
red only when an MQL breaches SLA.

## Gotchas

- **The SLA check covers MQLs that entered this period and are still MQL.** An MQL
  that already moved to SQL counts as worked; older MQLs from before the period
  aren't re-flagged every day. Widen `--days` to sweep an older backlog.
- **"Worked" means owner assigned AND a sales touch after the MQL timestamp**, from
  `hs_last_sales_activity_timestamp` or `notes_last_contacted`. These only hold the
  *latest* touch, so the script can't tell a touch at hour 2 from one at hour 40 —
  it reports who is *still* unworked, not who was worked late.
- **Conversion is cohort-based and immature for recent periods.** A contact who
  became MQL yesterday hasn't had time to become SQL. Compare "→ later (prior)",
  which uses the older, more settled cohort; the banner's leak line prefers it.
- **Contacts can skip stages** (lead → SQL, or straight to customer). "→ next"
  counts only the very next stage; "→ any later" is the true pass-through.
- **Entry times come from property history**, topped up with the "Became a … date"
  properties (`hs_lifecyclestage_<stage>_date`) where history is missing. Custom
  lifecycle stages are searched via `hs_v2_date_entered_<stageId>`; if that
  property isn't searchable the stage is still counted from other contacts'
  history, with a note.
- **Batch reads with history are 50 contacts per call** and each stage search
  caps at 10,000 contacts; very high-volume portals should shorten `--days`.
- **Source is `hs_analytics_source` (original source)** — the first-touch channel,
  not whatever drove the MQL.
- **Days are UTC** — period boundaries are relative to the run time in UTC.

## Layout

```
hubspot-lead-funnel-leakage/
  SKILL.md
  scripts/
    funnel.py       # entry point: stage-entry searches, lifecycle history, conversion, MQL SLA, by source
    hs_common.py    # auth, HTTP+retry, Search API, batch read, owners, pipelines (shared)
```
