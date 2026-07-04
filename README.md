# GTM Skills

Skills/rules for managing your day-to-day customer GTM CRM orgs.

Each skill is read-only, standard-library Python with a deterministic script plus
a semantic layer for Claude, and is `/loop`- and cron-friendly. **Salesforce**
skills borrow auth from the `sf` CLI's auto-refreshing token (or `SF_ACCESS_TOKEN`
+ `SF_INSTANCE_URL` for headless/CI). **HubSpot** skills use a private-app token in
`HUBSPOT_ACCESS_TOKEN`.

## Salesforce

| Skill | What it does |
|---|---|
| [salesforce-case-trends](salesforce-case-trends) | Day-over-day Case volume + semantic topic classification from Descriptions. |
| [salesforce-automation-monitor](salesforce-automation-monitor) | Morning health check across Bulk API v2, batch/scheduled Apex, and Platform Events. |
| [salesforce-activity-monitor](salesforce-activity-monitor) | Day-over-day rep activity (Tasks + Events); flags reps who went dark. |
| [salesforce-data-hygiene](salesforce-data-hygiene) | Read-only CRM data-quality audit across Opportunity / Account / Contact / Lead. |
| [gong-conversation-insights](gong-conversation-insights) | Gong managed-package call insights — volume, talk time, pipeline linkage, themes. |

## HubSpot

| Skill | What it does |
|---|---|
| [hubspot-deal-movement](hubspot-deal-movement) | Day-over-day deal-pipeline movement from property history — advances, slips, wins, losses. |
| [hubspot-ticket-trends](hubspot-ticket-trends) | Day-over-day Ticket volume + semantic topic classification from subject/content. |
| [hubspot-activity-monitor](hubspot-activity-monitor) | Day-over-day rep activity (calls/emails/meetings/tasks); flags reps who went dark. |
| [hubspot-data-hygiene](hubspot-data-hygiene) | Read-only CRM data-quality audit across Deals / Contacts / Companies. |
