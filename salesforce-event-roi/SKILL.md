---
name: salesforce-event-roi
description: Salesforce event ROI and follow-up audit for a connected org — for every event-type Campaign (Event, Webinar, Trade Show, Conference; configurable) it reports registered vs attended from CampaignMember Status / HasResponded, attendee Lead conversion, meetings booked with attendees after the event (Events within a follow-up window of the campaign EndDate), opportunities created on attendee accounts in that window with pipeline value, and cost per attendee / per opp — then lists every attendee with no follow-up activity (unworked) so marketing can hand the list to sales. Flags events that ended more than a week ago with too many unworked attendees under a Needs-attention / All-clear banner. Use whenever the user asks about event ROI, webinar or trade-show performance, conference pipeline, attendance or no-show rates, whether sales followed up on event leads, which event attendees were never contacted, or wants a post-event report — even if they don't say "skill" or "SOQL". Also trigger when wiring a recurring post-event follow-up check into a scheduled /loop or cron run.
---

# Salesforce Event ROI (attendance, follow-up, pipeline per event)

The event-focused companion to salesforce-campaign-attribution. Answers the two
questions marketing asks after every show or webinar: **did it pay off, and did
sales actually follow up with the people who came?** It reads event-type
**Campaign**s, their **CampaignMember**s, follow-up **Task**s / **Event**s on the
attendees, and **Opportunities** on attendee accounts.

- **`scripts/events.py` does the deterministic part** — scopes event campaigns by
  Type, splits registered vs attended, counts attendee lead conversions, meetings
  booked and opps created between the event start and EndDate +
  `--followup-days`, computes cost per attendee / per opp, and builds the
  **unworked-attendee list** (attended, no Task or Event logged in that window).
- **You (Claude) do the judgement part** — lead with the events whose attendees
  are going cold, hand over the unworked list grouped by owner, then compare events
  on attendance rate, cost per attendee and pipeline to say which formats are
  worth repeating.

Read-only (SOQL SELECTs). Standard library only. Auth is assumed connected — it
borrows the `sf` CLI's auto-refreshing token, or `SF_ACCESS_TOKEN` +
`SF_INSTANCE_URL` for headless runs.

## Default run

```bash
python3 scripts/events.py --target-org <alias>
```

Covers event campaigns that started or ended in the last 90 days, with a 14-day
follow-up window after each event's EndDate. If your org marks attendance with a
specific member status, pass `--attended-statuses "Attended,Visited Booth"`.

## How to present the result

1. **Lead with the banner.** If "Needs attention," name each event that ended more
   than `--grace-days` ago with too many unworked attendees, and the count.
2. **Hand over the unworked list** — the "hand to sales" table is the deliverable
   for marketing. Group it by owner (queues like "Lead Queue" usually mean nobody
   picked them up) and include record ids so it can be actioned.
3. **Then the ROI comparison** — attendance %, meetings, opps, pipeline and cost
   per attendee / per opp across events. Say which formats (webinar vs trade show)
   earn their cost.
4. Keep a quiet run short: the banner, the totals line, done.

## Flags

- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--days N` — events that started or ended in the last N days (default 90).
- `--types "Event,Webinar,Trade Show,Conference"` — Campaign.Type values to treat
  as events, each matched with `LIKE '%x%'` (default shown).
- `--where "Owner.Name='Ana'"` — extra SOQL filter on Campaign.
- `--followup-days N` — follow-up window after the event's EndDate (default 14).
- `--attended-statuses "Attended,..."` — member Status values that mean attended
  (default: `HasResponded = true`).
- `--grace-days N` — only alert on events that ended more than N days ago
  (default 7).
- `--max-unworked-pct P` — flag an event if more than P% of attendees have no
  follow-up (default 50).
- `--list-rows N` — rows in the unworked-attendee list (default 25; raise it to
  export the full hand-off list).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if any event past `--grace-days` has more than
  `--max-unworked-pct` unworked attendees (alert-only schedulers).
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## Wiring into a daily `/loop`

> Every weekday at 9am, run salesforce-event-roi against `snap-prod`. If any event
> that ended over a week ago still has more than 30% of attendees with no
> follow-up, list those attendees by owner so I can send them to sales.

Each iteration runs `python3 scripts/events.py --target-org snap-prod
--max-unworked-pct 30 --list-rows 200`. In a CLI-less cron/CI context, set
`SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` and add `--fail-exit` to go red only when
attendees are left unworked.

## Gotchas

- **"Attended" defaults to `HasResponded`.** That flag depends on which member
  statuses are marked "Responded" in each campaign — if your webinar platform syncs
  "Registered" as responded, attendance will read 100%. Use
  `--attended-statuses` to pin it to the real status values.
- **Follow-up = any Task or Event on the attendee** (lead, contact, or the contact
  a lead converted into) created between the event **start** and EndDate +
  `--followup-days` — so booth meetings logged during the show count. It uses the
  primary `WhoId` only; activities attached via shared-activity relations
  (`TaskRelation` / `EventRelation`) to a secondary contact are missed. Automated
  marketing-email tasks, if your org logs them, will count as "worked".
- **Meetings booked = Events created in the window** (when they were booked, not
  when they happen).
- **Opps are attributed by account and timing**, not by campaign source: any opp
  created on an attendee's account (contact's account, or a converted lead's
  account) in the window counts, and one opp can count for more than one event.
  Unconverted lead attendees have no account, so they can't produce opps here.
- **Cost falls back to BudgetedCost** when `ActualCost` is empty; events with no
  cost recorded show 0 and `—` for cost ratios.
- **The unworked list only includes finished events** (EndDate ≤ today); events
  still running appear in the scorecard but aren't handed over yet.
- **Amounts are unformatted by currency** — treat pipeline as approximate on a
  multi-currency org.

## Layout

```
salesforce-event-roi/
  SKILL.md
  scripts/
    events.py       # entry point: event campaigns, attendance, follow-up activity, opps, unworked list
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
```
