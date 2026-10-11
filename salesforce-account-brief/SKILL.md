---
name: salesforce-account-brief
description: One-page pre-meeting account brief from a connected Salesforce org — answers "I have a meeting with this customer in an hour, brief me." Takes an Account Id or name, then pulls the Account's core fields (type, industry, size, owner, location, description), key Contacts ranked by title seniority and recent activity, open opportunities and those closed recently (won/lost), open Cases by priority with escalations flagged, the last Tasks and Events logged on the account, and — if the Gong-for-Salesforce managed package is installed (Gong__ namespace, discovered at runtime) — the most recent Gong calls tied to the account or its opportunities, under a heads-up banner of what could bite in the meeting. Use whenever the user wants an account brief, account summary, customer overview, account 360, meeting prep, call prep, pre-QBR prep, or "what's going on with <account>" — who the contacts are, what's open, recent history, open support issues — even if they don't say "skill" or "SOQL". On-demand, not a scheduled monitor.
---

# Salesforce Account Brief (meeting in an hour)

Answers one question: **what do I need to know about this account before I walk
in?** One command gathers the account's people, deals, support issues, recent
touches and (if installed) Gong calls into a worksheet you turn into a one-page
brief.

The work splits the same way the other skills in this repo do:

- **`scripts/brief.py` does the deterministic part** — resolves the account,
  pulls core fields, ranks contacts, lists open + recently closed opps, open cases
  by priority, the last N Tasks/Events, and recent Gong calls, and puts the red
  flags (hot cases, past-due deals, no recent touch, recent losses) in a banner.
- **You (Claude) write the brief** — who they are, where the relationship stands,
  what's open and at risk, who's in the room, and three questions to ask. Read
  the activity notes and call titles for what's actually been discussed.

Read-only (describe + SOQL SELECTs). Standard library only. Auth is assumed
connected — it borrows the `sf` CLI's auto-refreshing token, or
`SF_ACCESS_TOKEN` + `SF_INSTANCE_URL` for headless runs.

## Default run

```bash
python3 scripts/brief.py --account "Acme Corp" --target-org <alias>
```

`--account` takes an Account Id (`001…`) or a name fragment. With a name, an exact
match wins, else the most recently modified match; the other matches are listed
in the notes so you can re-run with the right Id.

## How to present the result

Write **one page**, in this order:

1. **Heads-up first** — anything in the banner (escalated case, past-due deal,
   no touch in 30+ days, recent loss). This is what can derail the meeting.
2. **Who they are** — one or two lines from the snapshot (industry, size, how
   long they've been in the CRM, account owner).
3. **Where we stand** — open deals (stage, amount, next step), recent wins/losses,
   and the support picture.
4. **Who matters** — the top contacts and who we've actually been talking to
   (recent activity "With" column, Gong calls).
5. **Recent conversation** — themes from activity subjects/notes and call titles.
6. **Three questions to ask** grounded in the above (an open case, a stalled
   deal, an expansion angle).

If the notes say a name search matched several accounts, confirm which one
before writing the brief.

## Flags

- `--account ID|NAME` — required; Account Id or name fragment.
- `--target-org ALIAS` — org alias (omit = `sf` default org).
- `--days N` — window for "recently closed" opportunities (default 90).
- `--contacts N` — key contacts shown (default 8).
- `--activities N` — recent Tasks + Events shown (default 15).
- `--max-calls N` — recent Gong calls shown (default 10).
- `--namespace Gong` / `--call-object API_NAME` — Gong package prefix, or pin the
  call object (same as gong-conversation-insights).
- `--list-rows N` — rows per opp/case table (default 15).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — accepted for uniformity; a brief is on-demand and always exits 0.
- `--api-version 63.0` — pin instead of auto-detecting the org's latest.

## Wiring into a daily `/loop`

This is on-demand, but it chains well with a calendar:

> Every weekday at 7:30am, for each external meeting on my calendar today, run
> salesforce-account-brief against `snap-prod` for the attendee's company and
> give me a one-page brief per meeting.

Each brief runs `python3 scripts/brief.py --target-org snap-prod --account
"<company>"`. In a CLI-less context, set `SF_ACCESS_TOKEN` + `SF_INSTANCE_URL`.

## Gotchas

- **Activity comes from `Task.AccountId` / `Event.AccountId`**, which Salesforce
  derives from the related record — so activity logged against the account's
  contacts and opportunities is included. Email/calls logged outside Salesforce
  aren't.
- **Contact ranking is heuristic** — title keywords (C-level > VP > Director >
  Manager), recency of `LastActivityDate`, and appearing in recent activity. It's
  a starting list, not an org chart.
- **Gong is optional and discovered at runtime** with the same heuristics as
  gong-conversation-insights (namespace `Gong__`, call/conversation object, field
  mapping). Calls are matched via the call object's Account reference, else its
  Opportunity reference against this account's opps. If Gong isn't installed, the
  section is skipped with a note.
- **Sections degrade independently** — if the user can't read Case (or Task, or
  Contact), that section is noted as unavailable and the rest of the brief still
  renders. Fields are intersected with what describe says the user can see.
- **"Heads-up" thresholds are fixed**: hot case = escalated or High / Urgent /
  Critical priority; quiet = no activity in 30 days.

## Layout

```
salesforce-account-brief/
  SKILL.md
  scripts/
    brief.py        # entry point: resolve account, contacts, opps, cases, activity, Gong calls
    sf_common.py    # auth, HTTP, version detect, SOQL pagination (shared helper)
```
