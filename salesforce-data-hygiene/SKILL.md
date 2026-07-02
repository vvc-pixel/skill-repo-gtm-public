---
name: salesforce-data-hygiene
description: Read-only Salesforce CRM data-quality audit across the standard GTM objects (Opportunity, Account, Contact, Lead) for a connected org. Runs a set of independent checks — open opps with a past close date, missing Amount/Next Step, stale opps with no recent activity, accounts/leads owned by inactive users, contacts missing email or duplicated by email, orphan contacts, and unworked aging leads — each as a SOQL count plus a clickable sample of offenders, merged under a Needs-attention / All-clear banner with high-severity findings first. Use whenever the user wants to audit CRM data quality, find dirty/stale/incomplete records, check pipeline hygiene, find opps missing fields or past their close date, find duplicate or uncontactable contacts/leads, surface records owned by deactivated users, or get a morning data-hygiene report — even if they don't say "skill" or "SOQL". Also trigger when wiring a recurring hygiene audit into a scheduled /loop or cron run.
---

# Salesforce Data Hygiene (read-only CRM audit)

A morning "your CRM is lying to you" report. Runs a set of independent **checks**
across the standard GTM objects and tells you, per check, how many records are
dirty and shows a clickable sample — newest offenders first.

- **`scripts/hygiene.py` does the deterministic part** — for each area it
  describes the object, runs only the checks whose fields are visible, counts
  offenders via SOQL `COUNT()`, pulls a labelled sample, and merges everything
  under one **Needs attention / All clear** banner, highest severity first.
- **You (Claude) do the prioritization** — lead with the 🔴 high-severity rot
  (past-due open opps, aging unworked leads), then group the rest into a short
  "fix this week" list. Don't read out every 🟡 low-severity row.

Read-only (SOQL SELECTs, including `COUNT()` / `GROUP BY` aggregates). Standard
library only. Auth is assumed connected — it borrows the `sf` CLI's
auto-refreshing token, or `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` for headless runs.

## Default run

```bash
python3 scripts/hygiene.py --target-org <alias>
```

## Checks

| Area | Check | Severity |
|---|---|---|
| Opportunities | Open opps with a **past CloseDate** | 🔴 high |
| | Open opps **missing Amount** | 🟠 med |
| | Open opps with **no activity** in `--stale-days` | 🟠 med |
| | Open opps with **no Next Step** | 🟡 low |
| Accounts | Owned by an **inactive user** | 🟠 med |
| | Missing **Industry** | 🟡 low |
| Contacts | **Missing Email** | 🟠 med |
| | **Duplicate Email** (same email on 2+ contacts) | 🟠 med |
| | **No Account** (orphan) | 🟡 low |
| Leads | **Unworked + aging** (no activity, older than `--stale-days`) | 🔴 high |
| | **No Email and no Phone** (uncontactable) | 🟠 med |
| | Owned by an **inactive user** | 🟠 med |

Every check is skipped cleanly if its field isn't visible to the running user, so
a trimmed profile or a non-standard org degrades instead of erroring.

## How to present the result

1. **Lead with the banner**, then the 🔴 high-severity findings — these are the
   ones quietly costing pipeline (forecast-distorting past-due opps, leads rotting
   unworked).
2. **Group the mediums into a short worklist.** "23 contacts missing email, 8
   duplicate emails, 4 accounts on a deactivated owner" — one line each, with the
   sample links so someone can actually go fix them.
3. **Don't read every low-severity row.** Summarize the count and move on.

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--areas opps,accounts,contacts,leads` — which areas to audit (default all).
- `--stale-days N` — no-activity threshold for stale opps / aging leads (default 30).
- `--samples N` — sample offenders listed per check (default 5).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if any **high-severity** check has offenders
  (alert-only schedulers).
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## Wiring into a recurring `/loop`

> Every Monday at 8am, run salesforce-data-hygiene against the `snap-prod` org.
> Lead with the high-severity findings — past-due open opps and aging unworked
> leads — then a short worklist of the mediums with sample record links.

Each iteration runs `python3 scripts/hygiene.py --target-org snap-prod`. In a
CLI-less cron/CI context, set `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` and add
`--fail-exit` so the job goes red only when a high-severity check has offenders.

## Gotchas

- **Counts are org-wide**, not scoped to a rep — these are data-quality totals.
  Use the sample links to drill in; narrow by editing the area checks if you need
  a team cut.
- **`LastActivityDate` is a rollup** of Tasks/Events; orgs that don't log activity
  in Salesforce will show lots of "no activity" opps/leads that are actually being
  worked elsewhere. Calibrate `--stale-days` to how the team actually logs.
- **Duplicate-email** uses a `GROUP BY … HAVING COUNT > 1` aggregate capped at 200
  email groups for the sample; the headline count is the number of duplicated
  emails, not the number of duplicate records.
- **Severity is a fixed default**, not org truth — a "missing Industry" 🟡 may be
  irrelevant to one org and a real gap in another. Treat the ranking as a starting
  point.

## Layout

```
salesforce-data-hygiene/
  SKILL.md
  scripts/
    hygiene.py      # entry point: per-area checks, COUNT() + sample, severity banner
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
```
