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
`crm.objects.companies.read`), then export its token:

```bash
export HUBSPOT_ACCESS_TOKEN=pat-...
python3 hubspot-deal-movement/scripts/deals.py
```

## Skills

### Salesforce

| Skill | What it does |
|---|---|
| [salesforce-case-trends](salesforce-case-trends) | Day-over-day Case volume + semantic topic classification from Descriptions. |
| [salesforce-automation-monitor](salesforce-automation-monitor) | Morning health check across Bulk API v2, batch/scheduled Apex, and Platform Events. |
| [salesforce-activity-monitor](salesforce-activity-monitor) | Day-over-day rep activity (Tasks + Events); flags reps who went dark. |
| [salesforce-data-hygiene](salesforce-data-hygiene) | Read-only CRM data-quality audit across Opportunity / Account / Contact / Lead. |
| [gong-conversation-insights](gong-conversation-insights) | Gong managed-package call insights — volume, talk time, pipeline linkage, themes. |

### HubSpot

| Skill | What it does |
|---|---|
| [hubspot-deal-movement](hubspot-deal-movement) | Day-over-day deal-pipeline movement from property history — advances, slips, wins, losses. |
| [hubspot-ticket-trends](hubspot-ticket-trends) | Day-over-day Ticket volume + semantic topic classification from subject/content. |
| [hubspot-activity-monitor](hubspot-activity-monitor) | Day-over-day rep activity (calls/emails/meetings/tasks); flags reps who went dark. |
| [hubspot-data-hygiene](hubspot-data-hygiene) | Read-only CRM data-quality audit across Deals / Contacts / Companies. |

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
