---
name: hubspot-icp-fit-audit
description: Read-only HubSpot ICP-fit audit answering "are we filling the funnel with the wrong companies?" Compares the firmographics of companies behind new contacts/leads created in the window against companies with closed-won deals (the ICP baseline) across industry, employee-count bucket, annual-revenue bucket, country, and original source — per-segment share of new leads vs share of wins (over/under-indexing), deal win rate by segment, % of new leads missing a company or firmographics, and the share of new leads landing in segments with zero historical wins, broken down by acquisition channel. Use whenever the user wants to check lead quality or ICP fit in HubSpot, see whether marketing is bringing the right companies, find which channels or campaigns bring poor-fit leads, compare new leads to closed-won customers, profile the ideal customer from wins, or audit firmographic completeness of inbound — even if they don't say "skill". Auth is a private-app token (HUBSPOT_ACCESS_TOKEN). Also trigger when wiring a recurring lead-quality / ICP-fit check into a scheduled /loop or cron run.
---

# HubSpot ICP-Fit Audit (new leads vs won customers)

Volume dashboards say the funnel is full; this says **whether it's full of the
right companies.** The won-customer distribution is the empirical ICP, and every
new lead is scored against it.

- **`scripts/icp_fit.py` does the deterministic part** — searches contacts created
  in `--days`, closed deals (won + lost), resolves each deal's primary company via
  the v4 associations batch read, batch-reads company firmographics, and builds
  per-dimension tables: lead share vs won share (index), win rate by segment,
  missing-firmographics rates, and off-ICP share overall and by channel.
- **You (Claude) do the interpretation** — say which **channels** are bringing
  poor-fit leads (high off-ICP %, segments with no wins), which ICP segments are
  being under-fed, and whether missing firmographics are hiding the answer.

Read-only (Search API, batch reads, association batch reads). Standard library
only. Auth is a **private-app token** in `HUBSPOT_ACCESS_TOKEN` with
`crm.objects.contacts.read`, `crm.objects.companies.read`, and
`crm.objects.deals.read`. If deals/associations can't be read, the lead side
still reports and the banner says the baseline is missing.

## Default run

```bash
export HUBSPOT_ACCESS_TOKEN=pat-...
python3 scripts/icp_fit.py
```

New contacts from the last 30 days vs all-time closed-won companies. A lead is
**off-ICP** when its company's industry or employee bucket (`--icp-dims`) is a
known value that has **zero** won companies.

## Dimensions

| Dimension | Source property | Buckets |
|---|---|---|
| Industry | company `industry` | raw enum |
| Employees | company `numberofemployees` | 1-10, 11-50, 51-200, 201-500, 501-1000, 1001-5000, 5001+ |
| Annual revenue | company `annualrevenue` | <1M, 1M-10M, 10M-50M, 50M-100M, 100M-1B, 1B+ |
| Country | company `country` | normalized (US/USA → United States, UK/GB → United Kingdom) |
| Original source | contact `hs_analytics_source` (leads), company `hs_analytics_source` (wins) | raw enum |

## How to present the result

1. **Lead with the banner** — the off-ICP share of new leads vs the threshold. If
   it says *Thin ICP baseline*, say the comparison is directional only.
2. **Then the channel table** — this is the answer to "who's bringing the wrong
   companies." Name channels with high lead share and high off-ICP %, and
   contrast with the channels that produce wins.
3. **Then over/under-indexing** — 🚩 segments with no wins that are taking a big
   share of leads, and high-win-rate segments with index well below 100
   (under-fed ICP). Two or three bullets, not every row.
4. **Close with data gaps** — if a large share of leads has no company or no
   firmographics, say the audit can't see them and suggest enrichment.

## Flags

- `--days N` — new contacts created in the last N days (default 30).
- `--won-days N` — only deals closed in the last N days form the baseline
  (default all time; use it when the ICP has shifted).
- `--lifecycle lead,marketingqualifiedlead` — only count new contacts in these
  lifecycle stages (default all new contacts).
- `--icp-dims industry,employees` — dimensions used for the off-ICP test (any of
  industry, employees, revenue, country, source).
- `--max-officp-pct P` — `--fail-exit` threshold for off-ICP share (default 30).
- `--min-wins N` — won companies needed for a trustworthy baseline; below it the
  banner warns and `--fail-exit` won't trip (default 10).
- `--max-leads N` / `--max-deals N` — caps on contacts and closed deals scanned
  (HubSpot search hard-caps at 10,000).
- `--list-rows N` — segments per dimension table (default 15).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if the off-ICP share of classifiable new leads
  exceeds `--max-officp-pct`.

## Wiring into a weekly `/loop`

> Every Monday at 9am, run hubspot-icp-fit-audit for the last 30 days. Tell me
> what share of new leads is off-ICP, which channels are bringing the poor-fit
> companies, and which of our best-converting segments we're under-feeding.

Each iteration runs `python3 scripts/icp_fit.py`. Set `HUBSPOT_ACCESS_TOKEN` in
the scheduler env and add `--fail-exit` to go red only when off-ICP inflow
exceeds the threshold.

## Gotchas

- **The ICP is only as good as your wins.** A young portal with few closed-won
  deals has a thin baseline — every new segment looks "off-ICP." Respect the
  *Thin ICP baseline* banner, and widen or narrow `--won-days` deliberately.
- **"Zero wins" ≠ "bad fit"** — it can mean an untested segment. Use win rate
  and closed-deal count (shown in parentheses) to tell the two apart.
- **Off-ICP share uses classifiable leads** (at least one `--icp-dims` value
  known) as the denominator. Leads with no company or empty firmographics are
  reported separately as data gaps, never counted as off-ICP.
- **Lead → company uses `associatedcompanyid`** (the contact's primary company).
  Contacts with only non-primary company associations show as "(no company)".
- **Deal → company uses the Primary association**, falling back to the first
  associated company. Deals with no company are ignored for the baseline.
- **Distribution is per won company** (a customer with three won deals counts
  once); **win rate is per deal** (won ÷ closed for companies in the segment).
- **Source compares different things**: a lead's own original source vs the won
  company's original source — useful for channel mix, not a strict like-for-like.
- **Industry values are HubSpot's enum names** (e.g. `COMPUTER_SOFTWARE`); custom
  free-text industries fragment into many small segments.

## Layout

```
hubspot-icp-fit-audit/
  SKILL.md
  scripts/
    icp_fit.py      # entry point: new contacts + closed deals → companies, segment shares, off-ICP
    hs_common.py    # auth, HTTP+retry, Search API, batch read (shared helper)
```
