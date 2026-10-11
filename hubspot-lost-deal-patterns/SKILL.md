---
name: hubspot-lost-deal-patterns
description: HubSpot closed-lost deal analysis for a connected portal — "why are we losing?" Pulls deals that closed-lost over a window (default 90 days) versus the prior equal period and breaks losses down by lost reason (closed_lost_reason, plus hs_closed_lost_reason when present), by the pipeline stage each deal was lost from (read from dealstage property history), by owner, by amount bucket, and by deal age, with lost count and amount deltas and a spike flag. Emits the raw free-text lost reasons and deal names alongside a unigram/bigram term hint so you can cluster losses into real themes (price, competitor, no decision, timing, product gap). Use whenever the user asks why deals are being lost, wants loss reasons or a closed-lost analysis, win/loss review, competitor losses, which stage deals die in, lost revenue trends, or a monthly/quarterly loss-pattern digest — even if they don't say "skill". Auth is a private-app token (HUBSPOT_ACCESS_TOKEN). Also trigger when wiring a loss-pattern report into a scheduled /loop or cron run.
---

# HubSpot Lost-Deal Patterns (why are we losing?)

Answers: **where, with whom, and why are deals being lost — and is it getting
worse?** Losses are deals in a closed-lost stage with a `closedate` in the window.

- **`scripts/lost.py` does the deterministic part** — finds closed-lost stages
  from the deal pipelines, searches lost deals for this period and the prior one,
  reads `dealstage` history to find the stage each deal was lost *from*, and rolls
  up by reason / stage / owner / amount / age with deltas. It runs a keyword pass
  over the free-text reasons and dumps the raw reason + deal name per deal.
- **You (Claude) do the semantic part** — read the worksheet and cluster losses
  into ~5–10 real **themes**; free-text reasons ("went with X – cheaper", "pricing
  too high vs competitor") rarely group cleanly on their own. Report each theme's
  deal count and lost amount, and which themes grew vs the prior period. The term
  table is only a hint.

Read-only. Standard library only. Auth is a **private-app token** in
`HUBSPOT_ACCESS_TOKEN` (needs `crm.objects.deals.read`; `crm.schemas.deals.read`
lets it detect which lost-reason properties exist).

## Default run

```bash
export HUBSPOT_ACCESS_TOKEN=pat-...
python3 scripts/lost.py
```

Last 90 days vs the prior 90. `--days 30` for a monthly review; `--pipeline ID`
to focus on one pipeline.

## How to present the result

1. **Lead with the banner** — lost amount and count vs prior, and whether it's a
   ⚠️ spike. Note the share of losses with no reason recorded (a data gap worth
   fixing in itself).
2. **Then the themes** — your semantic clustering of the worksheet, largest lost
   amount first, with growth vs prior. Name the competitor(s) if they recur.
3. **Then where it happens** — the lost-from stage table (late-stage losses are
   the expensive ones), and any owner or amount bucket that over-indexes.
4. Close with one or two concrete hypotheses ("losing mid-market on price at
   Negotiation") rather than restating tables.

## Flags

- `--days N` — period length; compared against the prior N days (default 90).
- `--pipeline ID` — restrict to one deal pipeline (default all).
- `--spike-pct P` — flag a spike when lost amount rose ≥ P% vs prior (default 25).
- `--top-groups N` — rows per breakdown table (default 15).
- `--top-terms N` — rows in the term-hint table (default 20).
- `--list-rows N` — max deals in the worksheet, largest first (default 80).
- `--desc-chars N` — truncate each free-text reason (default 240).
- `--max-deals N` — cap deals scanned (HubSpot search hard-caps at 10,000).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero when lost amount spiked vs the prior period.

## Wiring into a daily `/loop`

> On the 1st of every month at 8am, run hubspot-lost-deal-patterns with --days 30.
> Tell me if losses spiked, then cluster the lost reasons into themes with deal
> count and amount, and which stage we're losing deals from.

Each iteration runs `python3 scripts/lost.py --days 30`. Set
`HUBSPOT_ACCESS_TOKEN` in the scheduler env and add `--fail-exit --spike-pct 50`
to go red only when lost amount jumps.

## Gotchas

- **"Lost in the window" uses `closedate`.** HubSpot typically stamps it when a
  deal moves to a closed stage, but reps can edit it; a backdated close date moves
  a loss into a different period.
- **Closed-lost = a stage with `isClosed` true and probability ≠ 1.0** in the
  pipeline metadata (same rule as deal-movement). Pipelines the token can't see
  are skipped.
- **Lost-from stage** is the newest non-lost value in `dealstage` history. A deal
  created directly in a lost stage shows `(created lost)`; if history can't be
  read the stage shows `(unknown)` and a note explains why.
- **Reason grouping is loose** (case/whitespace/period-insensitive) — near-duplicate
  free text still splits; that's what the semantic clustering is for.
  `hs_closed_lost_reason` is only shown when the property exists *and* has values.
- **The term hint runs over reason text only** (not deal names) and needs a term
  in ≥2 deals to surface.
- **Amounts are unformatted by currency** (raw `amount`). The 10,000-record search
  cap applies across both periods — narrow with `--pipeline` or `--days`.

## Layout

```
hubspot-lost-deal-patterns/
  SKILL.md
  scripts/
    lost.py         # entry point: lost-deal search, stage history, breakdowns, worksheet
    topics.py       # stdlib unigram/bigram term pass (copied from hubspot-ticket-trends)
    hs_common.py    # auth, HTTP+retry, Search API, batch read, owners, pipelines (shared)
```
