---
name: hubspot-form-and-list-health
description: Read-only HubSpot marketing-ops health check for a connected portal — forms, lists, and contact deliverability. Counts submissions per form in the recent window vs the prior window and flags forms that went silent (had traffic, now zero — usually a broken embed, redirect, or spam filter) and sudden submission drops; compares every list's size against a saved snapshot and flags lists that shrank or grew sharply plus empty active (dynamic) lists; and counts contacts that newly hard-bounced or unsubscribed in the window, all under a Needs-attention / Incomplete / All-clear banner. Use whenever the user wants to check HubSpot forms or lists, find broken or dead forms, see which forms stopped converting, monitor form submissions week over week, catch a list that suddenly emptied or ballooned, audit active lists, track hard bounces or unsubscribes, or get a marketing-ops morning health report — even if they don't say "skill". Auth is a private-app token (HUBSPOT_ACCESS_TOKEN). Also trigger when wiring a recurring forms/lists health check into a scheduled /loop or cron run.
---

# HubSpot Form & List Health (marketing-ops plumbing check)

The marketing-ops counterpart to hubspot-data-hygiene. Answers one question each
morning: **is the top-of-funnel plumbing still working?** A form that silently
stops submitting or a list that loses half its members rarely throws an error —
it just quietly costs pipeline.

- **`scripts/health.py` does the deterministic part** — pages each form's
  submissions back through the recent + prior window, diffs every list's size
  against the snapshot saved by the last run (`--state`), and confirms from
  property history *when* each contact hard-bounced or opted out.
- **You (Claude) do the judgement** — lead with forms that went silent (likely
  broken), explain list swings (an edited filter? a re-import? a purge?), and say
  whether the bounce/unsub trend points at a list-quality problem.

Read-only. Standard library only. Auth is a **private-app token** in
`HUBSPOT_ACCESS_TOKEN` with scopes `forms` (forms + submissions),
`crm.lists.read` (lists), and `crm.objects.contacts.read` (deliverability). Any
area the token can't read degrades to a one-line note and an **Incomplete**
banner; the rest still runs. Leave an area out on purpose with `--areas`.

## Default run

```bash
export HUBSPOT_ACCESS_TOKEN=pat-...
python3 scripts/health.py
```

Compares the last 7 days against the 7 days before. The **first run** only saves
the list-size baseline to `~/.cache/gtm-skills/hubspot-list-sizes.json` — list
change flags start on the second run.

## Checks

| Area | Check | Flag |
|---|---|---|
| Forms | Had ≥ `--min-prior` submissions in prior window, **zero now** | ⚠️ went silent (fails `--fail-exit`) |
| | Submissions fell ≤ `-drop-pct` vs prior window | ▼ drop |
| | Zero in both windows | dormant (listed, not flagged) |
| Lists | Size shrank ≥ `--list-change-pct` vs snapshot | ▼ shrank (fails `--fail-exit`) |
| | Size grew ≥ `--list-change-pct` vs snapshot | ▲ grew |
| | Active (DYNAMIC) list with 0 members | empty active list |
| Deliverability | Contacts newly hard-bounced / unsubscribed, recent vs prior | trend + portal total |

## How to present the result

1. **Lead with the banner**, then **forms that went silent** — these are the
   likely-broken ones (embed removed, page redirected, reCAPTCHA or integration
   failure). Name the form and its last submission date.
2. **Then list swings.** A sharp shrink on a dynamic list usually means a filter
   was edited or a referenced property was wiped; a sharp grow usually means an
   import or a loosened filter. Say which seems likelier from the list name/type.
3. **Submission drops and empty active lists** as a short worklist.
4. **Deliverability last** — call out a jump in hard bounces (bad list source)
   or unsubscribes (content/frequency problem). A quiet run is the banner line.
5. **Incomplete is not all clear**: say what couldn't be read.

## Flags

- `--days N` — window, compared against the prior equal window (default 7).
- `--areas forms,lists,deliverability` — which areas to run (default all).
- `--drop-pct P` — submission-drop threshold (default 50).
- `--min-prior N` — prior-window submissions needed before a form can flag
  silent/drop (default 3) — keeps low-traffic forms from crying wolf.
- `--max-forms N` / `--max-submissions N` — caps on forms checked (200) and
  submissions paged per form (2000; capped rows are marked and are lower bounds).
- `--state PATH` — list-size snapshot file (default
  `~/.cache/gtm-skills/hubspot-list-sizes.json`, keyed by portal).
- `--no-save` — compare against the snapshot without overwriting it.
- `--list-change-pct P` / `--list-min-size N` — list swing threshold (default 30%)
  and the size floor below which changes are ignored (default 50).
- `--max-members-scan N` — cap when a list has no size property and members are
  counted instead (default 10000).
- `--max-contacts N` — cap candidate contacts per deliverability signal (5000).
- `--list-rows N` — rows per detail table (default 25).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if a form that had traffic went silent, a list
  shrank sharply, or a check was incomplete.

## Wiring into a daily `/loop`

> Every weekday at 8am, run hubspot-form-and-list-health. Lead with any form that
> went silent or list that shrank sharply, then submission drops and empty active
> lists, then the bounce/unsubscribe trend.

Each iteration runs `python3 scripts/health.py`. Set `HUBSPOT_ACCESS_TOKEN` in
the scheduler env and add `--fail-exit` to go red only on a silent form, a list drop
or an incomplete check. Keep `--state` on a persistent disk — an ephemeral CI runner re-baselines
every run and never flags list changes.

## Gotchas

- **List change detection is snapshot-to-snapshot**, not a time window: the diff
  is against whenever the last run saved. Run on a steady cadence (or use
  `--no-save` for ad-hoc runs) so "shrank" means the same thing each time.
- **The first run per portal establishes the baseline** and flags nothing on lists.
- **Silent ≠ broken.** A campaign landing page that was retired on purpose looks
  identical to a broken embed. Read form names before raising an alarm.
- **Submissions are paged newest-first and capped per form** (`--max-submissions`).
  Very high-volume forms show "(capped)" and their prior count is a lower bound.
- **Form types checked**: `hubspot`, `captured` (non-HubSpot forms on tracked pages)
  and `flow`. Blog-comment and archived forms are skipped.
- **Lists cover every object type** (contact, company, deal lists); the size comes
  from `hs_list_size`, falling back to counting memberships.
- **Deliverability uses property history**: a contact is counted when
  `hs_email_hard_bounce_reason_enum` (fallback `hs_email_bounce`) or
  `hs_email_optout` flipped to set inside the window. Only contacts modified since
  the prior-window start are scanned, which is always a superset of the flips.
  `hs_email_optout` is "unsubscribed from all email" — per-subscription-type
  opt-outs are not counted.
- **Days are rolling 24h windows in UTC** from run time, not calendar days.

## Layout

```
hubspot-form-and-list-health/
  SKILL.md
  scripts/
    health.py       # entry point: form submissions, list-size snapshot diff, deliverability
    hs_common.py    # auth, HTTP+retry, Search API, batch read (shared helper)
```
