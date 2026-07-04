# GTM Skills

Skills/rules for managing your day-to-day customer GTM Salesforce orgs.

Each skill is read-only, standard-library Python with a deterministic script plus
a semantic layer for Claude. Auth is borrowed from the `sf` CLI's auto-refreshing
token, or `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` for headless/CI runs. All are
`/loop`- and cron-friendly.

| Skill | What it does |
|---|---|
| [salesforce-case-trends](salesforce-case-trends) | Day-over-day Case volume + semantic topic classification from Descriptions. |
| [salesforce-automation-monitor](salesforce-automation-monitor) | Morning health check across Bulk API v2, batch/scheduled Apex, and Platform Events. |
| [salesforce-activity-monitor](salesforce-activity-monitor) | Day-over-day rep activity (Tasks + Events); flags reps who went dark. |
| [salesforce-data-hygiene](salesforce-data-hygiene) | Read-only CRM data-quality audit across Opportunity / Account / Contact / Lead. |
| [gong-conversation-insights](gong-conversation-insights) | Gong managed-package call insights — volume, talk time, pipeline linkage, themes. |
