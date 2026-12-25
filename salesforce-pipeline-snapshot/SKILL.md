---
name: salesforce-pipeline-snapshot
description: Point-in-time Salesforce open-pipeline dashboard, read through Salesforce's hosted MCP server (sobject-reads). Rolls up open Opportunities into a headline (open count, total value, weighted value, average deal size) and breakdowns by stage, close month, forecast category, and owner, plus aging, a stale-deal count, and coverage against a target or quota. Use whenever the user wants a pipeline snapshot or dashboard, total or weighted open pipeline, pipeline by stage / owner / close month / forecast category, coverage vs quota, aging or stale open opportunities, or a morning pipeline rollup, even if they don't say "skill", "MCP" or "SOQL". This is where things stand; for what changed, use a deal-movement or forecast skill.
---

# Salesforce Pipeline Snapshot (point-in-time dashboard)

Where the pipeline **stands** right now. Salesforce does the math with aggregate
SOQL, so only totals come back, not one row per deal. You (Claude) run the
queries, check that they agree, and do the read.

## Connection

Needs the Salesforce hosted MCP server **`sobject-reads`**. If no connected
server offers a `soqlQuery` tool, stop and point the user to the
[setup guide](https://github.com/vvc-pixel/skill-repo-gtm-public/blob/main/docs/mcp-setup.md).
Don't fall back to another tool or invent numbers.

- **Only call `soqlQuery`, and only with `SELECT`.** If the connected server also
  has create, update or delete tools, never call them from this skill.
- Take the tool's input name from its schema. Salesforce's docs and the live tool
  have disagreed on it (`query` vs `q`).
- If more than one Salesforce org is connected, ask which one to use.

## Queries

`<scope>` is `IsClosed = false` plus anything the user asked for. Use the same
scope in every query, or the sections won't add up:

- This calendar quarter: `AND CloseDate = THIS_QUARTER`
  (fiscal: `THIS_FISCAL_QUARTER`).
- A team, type or region: e.g. `AND Type = 'New Business'`. In values the user
  gives you, escape `\` as `\\` and `'` as `\'`.

**1. By stage** (the headline is the sum of these rows)

```sql
SELECT StageName, COUNT(Id) n, SUM(Amount) amt, SUM(ExpectedRevenue) wt
FROM Opportunity WHERE <scope> GROUP BY StageName
```

**2. Stage order**

```sql
SELECT MasterLabel, SortOrder FROM OpportunityStage
WHERE IsActive = true ORDER BY SortOrder
```

**3. By close month**

```sql
SELECT CALENDAR_YEAR(CloseDate) y, CALENDAR_MONTH(CloseDate) m, COUNT(Id) n, SUM(Amount) amt
FROM Opportunity WHERE <scope>
GROUP BY CALENDAR_YEAR(CloseDate), CALENDAR_MONTH(CloseDate)
ORDER BY CALENDAR_YEAR(CloseDate), CALENDAR_MONTH(CloseDate)
```

**4. By forecast category**

```sql
SELECT ForecastCategoryName, COUNT(Id) n, SUM(Amount) amt, SUM(ExpectedRevenue) wt
FROM Opportunity WHERE <scope> GROUP BY ForecastCategoryName
```

**5. Top owners by weighted pipeline**

```sql
SELECT OwnerId, Owner.Name, COUNT(Id) n, SUM(Amount) amt, SUM(ExpectedRevenue) wt
FROM Opportunity WHERE <scope> GROUP BY OwnerId, Owner.Name
ORDER BY SUM(ExpectedRevenue) DESC NULLS LAST LIMIT 20
```

**6. Aging** - run for N = 30, 60, 90 and 180, then subtract neighbours to get the
buckets (30-60 days = older than 30 minus older than 60; under 30 = total minus
older than 30)

```sql
SELECT COUNT(Id) n FROM Opportunity WHERE <scope> AND CreatedDate < LAST_N_DAYS:30
```

**7. Stale** - no logged activity in more than 30 days, or ever (change 30 if asked)

```sql
SELECT COUNT(Id) n FROM Opportunity
WHERE <scope> AND (LastActivityDate = null OR LastActivityDate < LAST_N_DAYS:30)
```

## Check before reporting

- The counts from queries 1, 3 and 4 must match, and so must their `amt` totals.
  If they don't, a scope differs or data changed mid-run: rerun, and if it still
  disagrees, say so.
- Treat a null sum as 0. Average deal = total amount / total count.
- Coverage = total amount / target. Only show it if the user gave a target.
- Do the arithmetic with a code tool if you have one.
- If a query fails, report the section as unavailable with the error. A missing
  field is usually field-level security, not zero pipeline.

## How to present the result

1. **Lead with the headline** - total open, weighted, and (with a target)
   **coverage ratio + gap**. Coverage under ~3x is usually the story.
2. **Then the shape** - which stages (in stage order) and months carry the
   pipeline, and any thin spot.
3. **Discount the fluff** - call out the stale %; a big number propped up by stale
   deals isn't real coverage.
4. Keep it a dashboard: totals and tables, not a deal-by-deal readout. State the
   org, the scope and the time you ran it.

## Unattended runs

Salesforce's MCP servers need a signed-in user, so for cron or CI use the bundled
script. It covers the same sections over the REST API, using the `sf` CLI or
`SF_ACCESS_TOKEN` + `SF_INSTANCE_URL`:

```bash
python3 scripts/pipeline.py --quarter --target 2500000 --fail-exit --min-coverage 3
```

`--help` lists every flag.

## Gotchas

- **This is a snapshot, not a forecast.** Weighted is `ExpectedRevenue`
  (amount x probability), not the Forecasting module's number.
- **Results are limited to what the signed-in user can see.** Two people can get
  different totals. Say whose access was used if the number looks low.
- **Multi-currency orgs:** SOQL sums are in the org's default currency. The script
  adds raw deal amounts instead, so the two can differ.
- **Stale relies on logged Tasks/Events.** Orgs that don't log activity in
  Salesforce will over-report it.
- **Each query counts against the org's daily API limit** (10 per run).

## Layout

```
salesforce-pipeline-snapshot/
  SKILL.md          # MCP workflow (default)
  scripts/          # unattended runs only
    pipeline.py     # entry point
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
```
