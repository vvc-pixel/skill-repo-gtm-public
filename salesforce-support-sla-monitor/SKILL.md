---
name: salesforce-support-sla-monitor
description: Salesforce support SLA / backlog-risk monitor over open Cases for a connected org. Surfaces, worst-first, SLA milestone breaches (CaseMilestone violated or past target, when Entitlements/Milestones are configured), escalated cases still open, cases sitting unassigned in a queue past a breach age, the open backlog bucketed by age with the oldest listed, per-owner/queue workload, and optionally cases with no first response yet — under a Needs-attention / All-clear banner. Use whenever the user wants to monitor support SLAs, find cases breaching or about to breach, see aging or unassigned cases, check first-response gaps, review the support backlog by age or agent, or get a morning support-health report — even if they don't say "skill" or "SOQL". Also trigger when wiring a daily SLA check into a scheduled /loop or cron run.
---

# Salesforce Support SLA Monitor (open Cases)

The morning "what's breaching, or about to" check for support. Reads open **Case**
records and surfaces the risk signals worst-first, under a Needs-attention /
All-clear banner.

Read-only (SOQL SELECTs). Standard library only. Auth is assumed connected — it
borrows the `sf` CLI's auto-refreshing token, or `SF_ACCESS_TOKEN` +
`SF_INSTANCE_URL` for headless runs.

## What it flags

| Signal | How |
|---|---|
| **SLA milestone breaches** | `CaseMilestone` where violated or past target. Best-effort — skipped cleanly if Entitlements/Milestones aren't configured. |
| **Escalated & still open** | `IsEscalated = true` and not closed. |
| **Unassigned in a queue, aging** | Owner is a queue (id prefix `00G`) and the case is older than `--breach-hours` — nobody's picked it up. |
| **Aging backlog** | Every open case bucketed by age; oldest listed; per-owner/queue workload. |
| **No first response** (opt-in) | `--check-first-response`: oldest open cases with no outbound `EmailMessage` — a proxy for "never replied to." |

## Default run

```bash
python3 scripts/sla.py --target-org <alias>
```

## How to present the result

1. **Lead with the banner** — SLA violations first, then escalated-and-open, then
   unassigned-and-aging. These are the "act now" cases.
2. **Then the backlog shape** — the age distribution and the oldest cases give the
   context; the workload table shows where it's piling up.
3. If you passed `--check-first-response`, call out the never-responded cases —
   those are the worst customer experience.

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--breach-hours H` — open cases older than this are flagged as aging/at-risk
  (default 24).
- `--where "Priority='High'"` — extra SOQL filter (scope to a queue, record type,
  priority, etc.).
- `--oldest N` — rows in each "oldest/breaching" table (default 15).
- `--top-owners N` — rows in the workload table (default 20).
- `--check-first-response` / `--first-response-cap N` — also flag oldest open
  cases with no outbound email (checks the oldest N, default 200).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if anything is breaching/at-risk (alert-only).
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## Wiring into a daily `/loop`

> Every morning at 8am, run salesforce-support-sla-monitor against `snap-prod`
> with an 8-hour breach threshold. Lead with any SLA violation, escalated case, or
> case sitting unassigned in a queue too long.

Each iteration runs `python3 scripts/sla.py --target-org snap-prod --breach-hours 8`.
In a CLI-less cron/CI context, set `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` and add
`--fail-exit`.

## Gotchas

- **Milestones are optional.** Orgs without Entitlements/Milestones won't have
  `CaseMilestone`; the skill says so and leans on age + queue signals instead. A
  true contractual SLA view needs milestones configured.
- **First-response is a proxy, and opt-in.** It only sees outbound `EmailMessage`,
  so phone/chat-first responses register as "no response." It's off by default
  because it costs an extra query per 200 cases — turn it on deliberately.
- **Queue detection is by id prefix** (`00G` = queue/group vs `005` = user), which
  is reliable across orgs without needing owner-type describe.
- **Age is from `CreatedDate`**, not from an SLA clock — a case that was on-hold or
  reopened still ages by wall-clock time here.
- **Breach threshold is one number.** If you run different SLAs per priority, run
  the skill a few times with `--where "Priority='...'"` and different
  `--breach-hours`, or schedule the high-priority cut on a tighter threshold.

## Layout

```
salesforce-support-sla-monitor/
  SKILL.md
  scripts/
    sla.py          # entry point: open cases, milestones, escalations, aging, workload
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
```
