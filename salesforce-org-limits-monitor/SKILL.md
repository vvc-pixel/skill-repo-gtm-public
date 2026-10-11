---
name: salesforce-org-limits-monitor
description: Salesforce org-limits / platform-capacity dashboard for a connected org. Reads the /limits REST resource and reports every governor limit as used / max / % used, worst-first, flagging anything near its cap under a Needs-attention / All-clear banner — daily REST/SOAP API calls, data and file storage, async Apex executions, Bulk API batches/jobs, single/mass/workflow email, platform events, OData callouts, and the rest. Use whenever the user wants to check Salesforce org limits, API usage, storage capacity, governor limits, whether the org is near an API or storage cap, or get a morning platform-capacity/health report — even if they don't say "skill". Also trigger when wiring a daily limits check into a scheduled /loop or cron run.
---

# Salesforce Org Limits Monitor (platform capacity)

The "is the platform about to hit a wall" morning check. Reads the org's
`/limits` resource in a single GET and shows every governor limit as **used / max
/ % used**, sorted worst-first, with a banner when anything is near its cap.

Read-only (one GET). Standard library only. Auth is assumed connected — it borrows
the `sf` CLI's auto-refreshing token, or `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` for
headless runs.

## Default run

```bash
python3 scripts/limits.py --target-org <alias>
```

## How to present the result

1. **Lead with the banner.** If "Needs attention," name the limits at/above the
   threshold and their % — API calls and data/file storage are the usual
   suspects. A near-cap **DailyApiRequests** is the one that takes an org down.
2. **Mention the warn band** (60–80% by default) as a heads-up, not an alarm.
3. If all clear, one line: highest limit and its %, done.

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--threshold-pct P` — flag any limit at/above this % used (default 80).
- `--warn-pct P` — mark (don't flag) limits at/above this % (default 60).
- `--only-flagged` — show just the limits at/above the threshold.
- `--min-max N` — hide limits whose Max is below N (drops tiny/irrelevant caps).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if any limit is at/above the threshold.
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## Wiring into a daily `/loop`

> Every morning at 8am, run salesforce-org-limits-monitor against `snap-prod`.
> If any limit is above 80%, tell me which and the %; otherwise just say all clear.

Each iteration runs `python3 scripts/limits.py --target-org snap-prod`. In a
CLI-less cron/CI context, set `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` and add
`--fail-exit` so the job goes red only when a limit crosses the threshold.

## Gotchas

- **`/limits` is a point-in-time daily snapshot.** Daily counters (API requests,
  async Apex, email) reset on the org's rolling 24h window; storage is current.
  This is a snapshot, not a trend — run it on a schedule to watch the curve.
- **Only top-level limits with `Max`/`Remaining` are shown.** Some keys (e.g.
  `DailyApiRequests`) also carry a per-connected-app breakdown; the dashboard
  reports the org-wide number, not the per-app split.
- **Which limits exist depends on edition and features** — the set is whatever the
  org exposes, so two orgs won't show identical rows.

## Layout

```
salesforce-org-limits-monitor/
  SKILL.md
  scripts/
    limits.py       # entry point: GET /limits, used/max/%, worst-first, banner
    sf_common.py    # auth, HTTP, version detect (shared helper)
```
