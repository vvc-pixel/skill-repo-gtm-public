---
name: hubspot-deal-movement
description: Day-over-day HubSpot deal-pipeline movement for a connected portal, using the CRM property-change-history API to report what actually moved rather than just current state. Surfaces new deals, stage progressions and regressions, closed-won / closed-lost, amount changes, and close-date push-outs — bucketed into UTC days and compared recent day vs prior day, with risk (regressions, losses, slips) flagged first under a banner. Use whenever the user wants to monitor HubSpot pipeline, see which deals advanced/slipped/were won or lost, track stage changes or close-date pushes, spot deals losing momentum, or get a morning deal-movement digest — even if they don't say "skill". Auth is a private-app token (HUBSPOT_ACCESS_TOKEN). Also trigger when wiring a daily deal-movement digest into a scheduled /loop or cron run.
---

# HubSpot Deal Movement (day over day, from property history)

HubSpot records per-property change history, so this reads what **moved** — not
just the current snapshot. It's the GTM standout of the HubSpot skills because
stage/amount/close-date transitions are first-class history, not inferred.

- **`scripts/deals.py` does the deterministic part** — searches deals modified in
  the window, batch-reads their `dealstage` / `amount` / `closedate` change
  history, and classifies each change by UTC day using the pipeline's stage
  ordering (progression vs regression, closed-won vs lost, close-date slip).
- **You (Claude) do the read** — lead with the risk (regressions, losses,
  slips), then the wins and new deals, and narrate the day's net movement.

Read-only. Standard library only. Auth is a **private-app token** in
`HUBSPOT_ACCESS_TOKEN` (Settings → Integrations → Private Apps; needs
`crm.objects.deals.read`).

## Default run

```bash
export HUBSPOT_ACCESS_TOKEN=pat-...   # once per shell / in the scheduler env
python3 scripts/deals.py
```

Compares the most recent UTC day of movement against the prior one. `--days 7`
adds context; the day-over-day counts still use the two most recent days.

## How to present the result

1. **Lead with the banner** — regressions, losses, and pushed close dates on the
   recent day. These are the deals losing momentum; name them first.
2. **Then wins + new deals** — advanced/won, and new deals with amounts.
3. **The movement-by-kind table** is the at-a-glance day-over-day summary; use it
   to say whether the day was net-forward or net-back.
4. Keep a quiet day short: the banner line and the summary table.

## Flags

- `--days N` — window (default 2 = true day-over-day; 7/14 add context).
- `--pipeline ID` — restrict to one pipeline (default all).
- `--max-deals N` — cap deals scanned (HubSpot search hard-caps at 10,000).
- `--list-rows N` — rows per detail table (default 25).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if any risk event (regression/loss/slip) happened
  today (alert-only schedulers).

## Wiring into a daily `/loop`

> Every morning at 8am, run hubspot-deal-movement. Lead with any deal that
> regressed, was lost, or had its close date pushed out yesterday, then the wins
> and new deals, then the net day-over-day movement.

Each iteration runs `python3 scripts/deals.py`. Set `HUBSPOT_ACCESS_TOKEN` in the
scheduler environment and add `--fail-exit` to go red only on risk movement.

## Gotchas

- **Days are UTC calendar days** — a team in PST sees a shifted boundary (shared
  simplification across these skills).
- **Progression vs regression uses pipeline stage `displayOrder`.** Custom
  pipelines with unusual stage ordering are classified by that order; a
  re-ordered pipeline changes the meaning of "advanced."
- **Only deals modified in the window are scanned**, so a deal that hasn't changed
  won't appear — which is the point (this is a movement report, not a snapshot).
- **The 10,000-record search cap** applies to very high-volume portals; narrow
  with `--pipeline` or a shorter `--days` if you hit it.
- **Amounts are shown unformatted by currency** (no symbol) — HubSpot stores a
  raw number; multi-currency portals report in the deal's own amount.

## Layout

```
hubspot-deal-movement/
  SKILL.md
  scripts/
    deals.py        # entry point: search + history batch-read, classify, day-over-day
    hs_common.py    # auth, HTTP+retry, Search API, batch read, owners, pipelines (shared)
```
