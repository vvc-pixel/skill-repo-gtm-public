---
name: salesforce-campaign-attribution
description: Salesforce campaign attribution scorecard for a connected org — answers "which campaigns actually produced pipeline?" For every Campaign active or started in the window it joins CampaignMember counts by Status and responders (HasResponded), opportunities sourced (Opportunity.CampaignId, the primary campaign source) and influenced (CampaignInfluence, when Customizable Campaign Influence is enabled — auto-detected, degrades to a note), pipeline and closed-won amounts, and spend (ActualCost, else BudgetedCost) into cost per response, cost per opp, pipeline multiple, and ROI. Rolls up by Campaign Type and by parent campaign hierarchy, ranks best and worst campaigns, and flags spend that produced zero pipeline under a Needs-attention / All-clear banner. Use whenever the user asks about campaign ROI, campaign performance or attribution, marketing-sourced or marketing-influenced pipeline, cost per lead / response / opportunity, which channels or campaign types are working, where marketing budget is wasted, or wants a monthly/quarterly marketing pipeline review — even if they don't say "skill" or "SOQL". Also trigger when wiring a recurring campaign-attribution check into a scheduled /loop or cron run.
---

# Salesforce Campaign Attribution (which campaigns produced pipeline)

Answers the marketing question every quarter-end review circles back to: **which
campaigns actually produced pipeline, and which spent money for nothing?** It
reads the standard **Campaign**, **CampaignMember**, **Opportunity** and (when
enabled) **CampaignInfluence** objects.

- **`scripts/campaigns.py` does the deterministic part** — scopes campaigns active
  or started in the window, counts members by status and responders, sums sourced
  opportunities (primary campaign source) and influenced revenue share, computes
  cost per response / per opp, pipeline multiple and won ROI, rolls everything up
  by Type and by top-level parent, ranks best and worst, and flags zero-pipeline
  spend.
- **You (Claude) do the judgement part** — lead with the wasted spend, then say
  which campaign types and programs carry the pipeline, and frame the
  recommendation (double down / fix / cut). Weigh sourced vs influenced and point
  out where a young campaign simply hasn't had time to produce opps yet.

Read-only (SOQL SELECTs). Standard library only. Auth is assumed connected — it
borrows the `sf` CLI's auto-refreshing token, or `SF_ACCESS_TOKEN` +
`SF_INSTANCE_URL` for headless runs.

## Default run

```bash
python3 scripts/campaigns.py --target-org <alias>
```

Covers campaigns active or started in the last 90 days. Use `--days 180` (or
`365`) for a half-year / annual review, and `--min-cost 5000` to ignore small
spend when flagging.

## How to present the result

1. **Lead with the banner.** If "Needs attention," name the campaigns that spent
   over `--min-cost` with **zero pipeline** (sourced and influenced) and their cost
   — that's the actionable list.
2. **Then the winners** — the Best table: which campaigns sourced the most
   pipeline and at what multiple / ROI. Call out strong cost per opp.
3. **Then the shape** — the by-Type and by-parent rollups say which *channels* and
   *programs* work; that's usually the real budget recommendation.
4. **Sourced vs influenced.** Where influence is on, mention campaigns that look
   weak on sourced but strong on influenced (typically nurture / events) — don't
   recommend cutting them on sourced numbers alone.
5. Keep it a scorecard: totals, rankings, rollups — not a campaign-by-campaign
   readout unless asked.

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--days N` — campaigns active or started in the last N days (default 90).
- `--where "Type='Webinar'"` — extra SOQL filter on Campaign (scope to a type,
  owner, region field, etc.).
- `--min-cost X` — flag campaigns whose spend is above X with zero pipeline
  (default 0 = any spend).
- `--min-age-days N` — only flag campaigns that started at least N days ago, so a
  week-old campaign isn't called a failure (default 14; `0` to flag everything).
- `--influence-model NAME` — CampaignInfluenceModel DeveloperName or label to use
  for influenced pipeline (default: the org's default model).
- `--top N` — rows in the best / worst rankings (default 10).
- `--list-rows N` — rows in the per-campaign scorecard and flagged list (default 25).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if any campaign with spend > `--min-cost` has
  zero pipeline (alert-only schedulers).
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## Wiring into a daily `/loop`

> Every Monday at 8am, run salesforce-campaign-attribution against `snap-prod`.
> Lead with any campaign that spent more than 5k with zero pipeline, then the top
> campaigns by sourced pipeline and which campaign types are paying back.

Each iteration runs `python3 scripts/campaigns.py --target-org snap-prod
--min-cost 5000`. In a CLI-less cron/CI context, set `SF_ACCESS_TOKEN` +
`SF_INSTANCE_URL` and add `--fail-exit` to go red only on zero-pipeline spend.

## Gotchas

- **Sourced = primary campaign source only.** `Opportunity.CampaignId` holds one
  campaign per opp, so sourced numbers never double-count — but they also give
  every bit of credit to whichever campaign was set as primary (often first or
  last touch, depending on your org's process).
- **Influenced needs Customizable Campaign Influence.** The script detects
  `CampaignInfluenceModel`; if it isn't enabled (or the user lacks access),
  influenced columns drop out with a one-line note. Influenced $ is the model's
  `RevenueShare`, and in most models the primary campaign also gets influence
  credit — **don't add sourced and influenced together** as "total pipeline".
- **"Pipeline" is everything sourced, all-time.** Sourced pipeline sums `Amount`
  of every opp with that primary campaign (open, won, and lost), regardless of
  when the opp was created. Won is shown separately; ROI = (won − cost) / cost.
- **Cost falls back to BudgetedCost** (marked `*`) when `ActualCost` is empty, and
  reads 0 when neither is set — campaigns with no cost recorded never flag and
  show `—` for cost ratios. Fill in ActualCost for a meaningful ROI.
- **Amounts are unformatted by currency.** Aggregate `SUM(Amount)` is in the
  corporate currency on multi-currency orgs; treat totals as approximate there.
- **Hierarchy rollup walks `ParentId`** up to the top-level campaign (max 5
  levels), fetching ancestors outside the window. Child campaign numbers are not
  pre-summed by Salesforce here — the rollup sums only the in-scope campaigns.
- **Responses come from `HasResponded`**, which depends on which member statuses
  are marked "Responded" in each campaign's status setup.

## Layout

```
salesforce-campaign-attribution/
  SKILL.md
  scripts/
    campaigns.py    # entry point: campaigns, members, sourced/influenced opps, cost, rollups, ranking
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
```
