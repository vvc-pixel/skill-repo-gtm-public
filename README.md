# GTM Skills

Claude skills for managing your day-to-day customer GTM CRM orgs — **Salesforce**
and **HubSpot**. Each one turns a recurring "what changed / what needs attention"
question into a single command you can run by hand or on a schedule.

Every skill follows the same design:

- **Read-only.** SOQL `SELECT`s / REST `GET`s on Salesforce; Search API + batch
  reads on HubSpot. Nothing is ever written back to your org.
- **Standard-library Python.** No `pip install`, no dependencies to manage.
- **Deterministic script + semantic layer.** The script does the exact, boring
  part (query, bucket by UTC day, compute deltas, rank movers). Claude does the
  judgement part (classify topics, prioritize, narrate).
- **`/loop`- and cron-friendly.** Each has a `--fail-exit` flag so a scheduler can
  go red only when something actually needs attention.

## Requirements

- Python 3.8+ (standard library only).
- **Salesforce skills:** the [`sf` CLI](https://developer.salesforce.com/tools/salesforcecli)
  authenticated to your org, *or* `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` env vars.
- **HubSpot skills:** a private-app token in `HUBSPOT_ACCESS_TOKEN`.

## Setup

### MCP servers (pilot)

Two skills now read your CRM through the vendors' hosted MCP servers, with no
token or CLI needed for interactive use:
[salesforce-pipeline-snapshot](salesforce-pipeline-snapshot) and
[hubspot-ticket-trends](hubspot-ticket-trends). Follow the
[MCP setup guide](docs/mcp-setup.md).

The rest, and any scheduled run, use the script setup below.

### Salesforce

Authenticate the `sf` CLI once — the skills borrow its auto-refreshing token, so
scheduled runs never expire:

```bash
sf org login web --alias my-org
python3 salesforce-case-trends/scripts/cases.py --target-org my-org
```

For headless / CI where the CLI isn't available, set an access token instead:

```bash
export SF_ACCESS_TOKEN=00D...        # a valid session/access token
export SF_INSTANCE_URL=https://my-org.my.salesforce.com
python3 salesforce-case-trends/scripts/cases.py
```

### HubSpot

Create a **private app** in HubSpot (Settings → Integrations → Private Apps) with
the CRM read scopes the skill needs (e.g. `crm.objects.deals.read`,
`crm.objects.tickets.read`, `crm.objects.contacts.read`,
`crm.objects.companies.read`; marketing skills also need `forms`, `content` /
`marketing-email`, and `crm.lists.read` — each SKILL.md lists its scopes), then
export its token:

```bash
export HUBSPOT_ACCESS_TOKEN=pat-...
python3 hubspot-deal-movement/scripts/deals.py
```

## Skills by persona

Pick the section for the person who will read the report. Platform is in the
skill name (`salesforce-*`, `hubspot-*`).

### Sales — AEs, managers, sales leaders

| Skill | What it does |
|---|---|
| [salesforce-deal-risk-radar](salesforce-deal-risk-radar) | Ranks open opps at risk of slipping — gone quiet, close date pushed 2+ times, stuck past the org's median time in stage, past due, shrinking amount — with reasons, grouped by owner. |
| [salesforce-forecast-call-prep](salesforce-forecast-call-prep) | Week-over-week forecast prep — Closed/Commit/Best Case/Pipeline now vs N days ago, moves in and out of Commit, slips, new deals, per-owner rollup with optional quota attainment. |
| [salesforce-account-brief](salesforce-account-brief) | One-page pre-meeting brief — account snapshot, key contacts, open and recently closed opps, open cases, recent activity, and Gong calls if installed. |
| [salesforce-renewal-watch](salesforce-renewal-watch) | Renewals in the next 90 days (renewal opps and/or Contract end dates) ranked by risk — cases/escalations, case trend, account silence, stage lag, downsell. |
| [salesforce-rep-scorecard](salesforce-rep-scorecard) | Per-rep manager scorecard vs prior period — activity, pipeline created, won, win rate, cycle, deal size, stale opps; flags below-median and zero-activity reps. |
| [salesforce-pipeline-snapshot](salesforce-pipeline-snapshot) | **MCP.** Point-in-time open-pipeline dashboard — value/weighted by stage, month, owner, category; coverage vs target. |
| [salesforce-activity-monitor](salesforce-activity-monitor) | Day-over-day rep activity (Tasks + Events); flags reps who went dark. |
| [gong-conversation-insights](gong-conversation-insights) | Gong managed-package call insights — volume, talk time, pipeline linkage, themes. |
| [hubspot-deal-movement](hubspot-deal-movement) | Day-over-day deal-pipeline movement from property history — advances, slips, wins, losses. |
| [hubspot-lost-deal-patterns](hubspot-lost-deal-patterns) | Closed-lost analysis vs prior period — by reason, lost-from stage, owner, amount, age; raw reasons for semantic theme clustering. |
| [hubspot-activity-monitor](hubspot-activity-monitor) | Day-over-day rep activity (calls/emails/meetings/tasks); flags reps who went dark. |

### Marketing — demand gen, marketing ops

| Skill | What it does |
|---|---|
| [salesforce-campaign-attribution](salesforce-campaign-attribution) | Which campaigns produced pipeline — members and responses, sourced and influenced opps, pipeline and won $, cost per response/opp, ROI; flags spend with zero pipeline. |
| [salesforce-event-roi](salesforce-event-roi) | Event/webinar/trade-show ROI — registered vs attended, lead conversion, meetings and opps in the follow-up window, plus a list of unworked attendees to hand to sales. |
| [hubspot-lead-funnel-leakage](hubspot-lead-funnel-leakage) | Where leads stall — lifecycle-stage entries vs prior period, stage conversion, median time in stage, MQLs past SLA, by source. |
| [hubspot-form-and-list-health](hubspot-form-and-list-health) | Forms that went silent or dropped, sharp list-size swings vs a saved snapshot, empty active lists, new hard bounces and unsubscribes. |
| [hubspot-email-performance-digest](hubspot-email-performance-digest) | Weekly marketing-email performance vs the portal's 90-day median — unsub/bounce/spam outliers first, best sends by click rate. |
| [hubspot-icp-fit-audit](hubspot-icp-fit-audit) | New-lead companies vs closed-won customers by industry, size, revenue, country and source — finds off-ICP inflow and which channels bring it. |

### Healthcare & Life Sciences — Health Cloud, med-device / pharma field teams

These skills are **designed to reduce PHI exposure** — see [PHI handling](#phi-handling).

| Skill | What it does |
|---|---|
| [salesforce-health-referral-leakage](salesforce-health-referral-leakage) | Referral volume per referring provider/facility over rolling weeks — providers who went to zero, dropped, or are new; status funnel and referral-to-appointment lag. |
| [salesforce-health-care-plan-gaps](salesforce-health-care-plan-gaps) | Overdue care-plan work — high-priority overdue tasks, missed follow-ups, goals past target, stale plans, by owner / care team / program. |
| [salesforce-health-outreach-sla](salesforce-health-outreach-sla) | Patient intake/referral first-contact SLA — open breaches, at-risk, unassigned in queue, late contacts, time-to-contact by queue/owner. |
| [salesforce-hcp-engagement](salesforce-hcp-engagement) | HCP field coverage for pharma/med-device reps — touches vs call targets per tier, reps ranked by coverage gap, top-tier HCPs not seen. |
| [salesforce-adverse-event-triage](salesforce-adverse-event-triage) | Screens open Cases that look like adverse events or product complaints but aren't routed — keyword match, reporting-clock check, redacted snippets. A screening aid, not a pharmacovigilance replacement. |
| [salesforce-health-consent-audit](salesforce-health-consent-audit) | Pre-outreach consent audit across the Salesforce consent model plus legacy opt-outs; flags opted-out or unconsented people in active Campaigns. |

### Admin, RevOps & Support

| Skill | What it does |
|---|---|
| [salesforce-org-limits-monitor](salesforce-org-limits-monitor) | Platform-capacity dashboard from `/limits` — API, storage, async Apex, bulk, email, near-cap banner. |
| [salesforce-automation-monitor](salesforce-automation-monitor) | Morning health check across Bulk API v2, batch/scheduled Apex, and Platform Events. |
| [salesforce-data-hygiene](salesforce-data-hygiene) | Read-only CRM data-quality audit across Opportunity / Account / Contact / Lead. |
| [hubspot-data-hygiene](hubspot-data-hygiene) | Read-only CRM data-quality audit across Deals / Contacts / Companies. |
| [salesforce-support-sla-monitor](salesforce-support-sla-monitor) | Open-case SLA/backlog risk — milestone breaches, escalations, aging, unassigned-in-queue, first-response gaps. |
| [salesforce-case-trends](salesforce-case-trends) | Day-over-day Case volume + semantic topic classification from Descriptions. |
| [hubspot-ticket-trends](hubspot-ticket-trends) | **MCP.** Day-over-day Ticket volume + semantic topic classification from subject/content. |

## PHI handling

The healthcare skills share [`phi_guard.py`](.shared/phi_guard.py) (canonical copy
in `.shared/`, copied verbatim into each skill's `scripts/`). Safety is enforced in
code, not in the prompt:

- Every SOQL select list is checked; a query naming a patient field (Name,
  Birthdate, Email, Phone, address, MRN, free-text Description…) is refused.
- Patients appear only as salted, non-reversible pseudonyms (`P-3f9a1c`).
- Free text, where a skill genuinely needs it, is scrubbed with `redact()` first
  (best-effort pattern matching, so it can miss identifiers).
- Counts below a minimum cell size are shown as `<5`.

Set `PHI_GUARD_SALT` in the scheduler env so pseudonyms are stable across runs,
and `PHI_GUARD_MIN_CELL` to change the suppression threshold. This reduces PHI
exposure to the model; it is not a compliance certification — your BAA and
compliance obligations still apply.

## Usage

Each skill has a `SKILL.md` that Claude reads to know when and how to run it, plus
a `scripts/` folder with the entry point. Run one directly:

```bash
python3 <skill>/scripts/<entry>.py [flags]
```

Common flags shared across the skills:

| Flag | Purpose |
|---|---|
| `--days N` | Lookback window (default 2 = true day-over-day; 7/14 add context). |
| `--out PATH` | Also write the markdown report to a file. |
| `--html PATH` | Also write a dark-themed standalone HTML report. |
| `--fail-exit` | Exit non-zero only when something needs attention (for schedulers). |

Pass `--help` to any script for its full flag set.

## Scheduling

Every skill is built to run unattended on a morning cadence. Wire one into a
Claude `/loop` in plain English, for example:

> Every morning at 8am, run salesforce-case-trends against the `snap-prod` org.
> Give me the day-over-day volume change, then the top trending topics.

Or run it from cron/CI with the token env vars set and `--fail-exit` so the job
goes red only on a real signal. See each skill's `SKILL.md` for a tailored
scheduling recipe.

## License

[MIT](LICENSE)
