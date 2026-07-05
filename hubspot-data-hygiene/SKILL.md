---
name: hubspot-data-hygiene
description: Read-only HubSpot CRM data-quality audit across Deals, Contacts, and Companies for a connected portal. Runs a set of independent checks — open deals with a past close date, missing amount, no recent sales activity, or no owner; contacts missing email or uncontactable (no email and no phone) or unowned; companies missing domain, industry, or owner — each as a Search API count plus a clickable sample of offenders, merged under a Needs-attention / All-clear banner with high-severity findings first. Use whenever the user wants to audit HubSpot data quality, find dirty/stale/incomplete records, check pipeline hygiene, find deals missing fields or past their close date, find uncontactable contacts, surface unassigned records, or get a morning data-hygiene report — even if they don't say "skill". Auth is a private-app token (HUBSPOT_ACCESS_TOKEN). Also trigger when wiring a recurring hygiene audit into a scheduled /loop or cron run.
---

# HubSpot Data Hygiene (read-only CRM audit)

The HubSpot analog of salesforce-data-hygiene. A morning "your CRM is lying to
you" report: per check, how many records are dirty and a clickable sample.

- **`scripts/hygiene.py` does the deterministic part** — for each area it runs a
  Search API query per check, reads the response `total` as the offender count,
  pulls a labelled sample (with a deep link to the HubSpot record), and merges
  everything under one **Needs attention / All clear** banner, highest severity
  first.
- **You (Claude) do the prioritization** — lead with the 🔴 high-severity rot
  (past-due open deals), then a short "fix this week" worklist of the mediums.

Read-only. Standard library only. Auth is a **private-app token** in
`HUBSPOT_ACCESS_TOKEN` (needs `crm.objects.deals.read`, `...contacts.read`,
`...companies.read`).

## Default run

```bash
export HUBSPOT_ACCESS_TOKEN=pat-...
python3 scripts/hygiene.py
```

## Checks

| Area | Check | Severity |
|---|---|---|
| Deals | Open deals with a **past close date** | 🔴 high |
| | Open deals **missing Amount** | 🟠 med |
| | Open deals with **no sales activity** in `--stale-days` | 🟠 med |
| | Open deals with **no owner** | 🟠 med |
| Contacts | **Missing Email** | 🟠 med |
| | **No email and no phone** (uncontactable) | 🟠 med |
| | **No owner** | 🟡 low |
| Companies | **Missing Domain** | 🟠 med |
| | **No owner** | 🟡 low |
| | **Missing Industry** | 🟡 low |

## How to present the result

1. **Lead with the banner**, then the 🔴 high-severity findings — past-due open
   deals quietly distort the forecast.
2. **Group the mediums into a short worklist** with sample links so someone can go
   fix them. One line each.
3. **Don't read every low-severity row** — summarize the count and move on.

## Flags

- `--areas deals,contacts,companies` — which areas to audit (default all).
- `--stale-days N` — no-activity threshold for stale deals (default 30).
- `--samples N` — sample offenders listed per check (default 5).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if any **high-severity** check has offenders.

## Wiring into a recurring `/loop`

> Every Monday at 8am, run hubspot-data-hygiene. Lead with the high-severity
> findings — past-due open deals — then a short worklist of the mediums with
> sample record links.

Each iteration runs `python3 scripts/hygiene.py`. Set `HUBSPOT_ACCESS_TOKEN` in
the scheduler env and add `--fail-exit` so the job goes red only when a
high-severity check has offenders.

## Gotchas

- **Counts are portal-wide**, not scoped to a rep — these are data-quality totals.
  Use the sample links to drill in.
- **"No sales activity"** uses `hs_last_sales_activity_timestamp`; portals that
  don't log sales activity in HubSpot will show many stale-looking deals that are
  actually worked elsewhere. Calibrate `--stale-days` to how the team logs.
- **No duplicate-email check** — HubSpot enforces unique contact emails by
  default, so duplicates are rare by construction (unlike Salesforce).
- **Severity is a fixed default**, not portal truth — "missing Industry" 🟡 may be
  irrelevant to one portal and a real gap in another. Treat it as a starting point.
- **Deep links need the portal id**, fetched from account details; if the token
  lacks that scope, samples fall back to record ids.

## Layout

```
hubspot-data-hygiene/
  SKILL.md
  scripts/
    hygiene.py      # entry point: per-area Search checks, total + sample, severity banner
    hs_common.py    # auth, HTTP+retry, Search API (shared helper)
```
