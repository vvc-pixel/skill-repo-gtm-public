---
name: hubspot-email-performance-digest
description: Weekly HubSpot marketing-email performance digest for a connected portal. For every marketing email published in the window, computes sent, delivered, open rate, click rate, click-to-open rate (CTOR), bounce rate, unsubscribe rate, and spam reports; compares each send against the portal's trailing-90-day median; flags sends over unsubscribe/bounce thresholds and unsub/bounce/spam outliers first, then the best performers and underperformers by click rate; and rolls results up by campaign and email type under a Needs-attention / Incomplete / All-clear banner. Use whenever the user wants a HubSpot email report, weekly email performance recap, newsletter or campaign email stats, open/click/CTOR benchmarks, which emails had high unsubscribes or bounces or spam complaints, best- and worst-performing sends, or how this week's emails compare to normal — even if they don't say "skill". Auth is a private-app token (HUBSPOT_ACCESS_TOKEN). Also trigger when wiring a weekly email digest into a scheduled /loop or cron run.
---

# HubSpot Email Performance Digest (weekly, vs portal median)

A Monday-morning "how did last week's emails do?" report that judges each send
against **this portal's own normal**, not an industry benchmark.

- **`scripts/email_digest.py` does the deterministic part** — lists marketing
  emails with stats (Marketing Emails API v3), computes per-send rates, takes the
  median of the trailing `--baseline-days` as the baseline, and ranks threshold
  breaches, unsub/bounce/spam outliers, and best/worst sends by click rate.
- **You (Claude) do the read** — lead with the sends that hurt the list (unsubs,
  bounces, spam), then what worked and why it might have (subject, audience,
  campaign), and close with one or two suggestions.

Read-only. Standard library only. Auth is a **private-app token** in
`HUBSPOT_ACCESS_TOKEN` with the `content` scope (marketing emails; some portals
label it `marketing-email`). Requires **Marketing Hub** — a 403 gives an
**Incomplete** banner and a one-line note.

## Default run

```bash
export HUBSPOT_ACCESS_TOKEN=pat-...
python3 scripts/email_digest.py
```

Reports emails published in the last 7 days against the median of sends from
the prior 83 days (the 90-day trailing window minus this week). If the portal has
fewer than 3 baseline sends, the baseline includes this week and says so.

## Metrics

| Metric | Formula |
|---|---|
| Open rate | opens ÷ delivered |
| Click rate | clicks ÷ delivered |
| CTOR | clicks ÷ opens |
| Bounce rate | bounces ÷ sent |
| Unsub rate | unsubscribes ÷ delivered |
| Spam rate | spam reports ÷ delivered |

## How to present the result

1. **Lead with the banner**, then any 🔴 **threshold breaches** — a send over the
   unsub or bounce limit is a list-health problem (bad segment, stale import,
   frequency fatigue). Name the email and the audience if obvious.
2. **Then the ⚠️ outliers** above the portal median on unsub/bounce/spam.
3. **Then best performers by click rate / CTOR** — not open rate (see Gotchas).
   Offer a hypothesis for why they worked.
4. **Campaign and type roll-ups** for the at-a-glance picture; one line on
   whether the week was above or below the portal's normal.
5. A quiet week is the banner plus the window-vs-baseline table.
6. **Incomplete is not all clear**: say what couldn't be read.

## Flags

- `--days N` — emails published in the last N days (default 7).
- `--baseline-days N` — trailing window for the median (default 90).
- `--min-sends N` — ignore emails sent to fewer people for medians/flags (default
  100) — a 20-person test send shouldn't trip an unsub alarm.
- `--outlier-pct P` — how far from the median counts as an outlier (default 50%).
  Bad-metric outliers must also clear a small absolute floor (unsub 0.1%,
  bounce 0.5%, spam 0.05%).
- `--max-unsub-pct P` / `--max-bounce-pct P` — hard thresholds (defaults 0.5% /
  2.0%).
- `--types BATCH_EMAIL,AB_EMAIL,...` — restrict to email types (default all).
- `--max-emails N` / `--max-stat-calls N` — caps on emails listed (3000) and
  per-email statistics fallback calls (300).
- `--list-rows N` — rows per detail table (default 25).
- `--out PATH` / `--html PATH` — also write markdown / a dark-themed HTML file.
- `--fail-exit` — exit non-zero if any send (≥ `--min-sends` sent) exceeds
  `--max-unsub-pct` or `--max-bounce-pct`, or this window's stats couldn't be read.

## Wiring into a weekly `/loop`

> Every Monday at 8am, run hubspot-email-performance-digest. Lead with any send
> over the unsubscribe or bounce thresholds, then the outliers, then the best
> performers by click rate, and finish with how the week compared to our normal.

Each iteration runs `python3 scripts/email_digest.py`. Set
`HUBSPOT_ACCESS_TOKEN` in the scheduler env and add `--fail-exit` to go red only
when a send breaches the unsub/bounce limits or the stats can't be read.

## Gotchas

- **Apple Mail Privacy Protection inflates opens.** MPP pre-fetches images, so a
  large share of "opens" are machine opens — open rate and CTOR are both
  distorted. Lead with **click rate**; treat open rate as directional only.
- **Stats are lifetime-to-date**, not window-only. A send from yesterday hasn't
  finished accruing clicks; compare it cautiously against older sends.
- **Automated / workflow emails** are published once and send continuously, so
  their stats are cumulative since publish and they only appear when published
  in the window. Use `--types BATCH_EMAIL,AB_EMAIL` for a pure broadcast digest.
- **Send date** is the later of `publishDate` (the scheduled time) and
  `publishedAt`. Drafts and emails with nothing sent yet are left out.
- **A/B tests** appear as separate variant emails.
- **Stats source**: `/marketing/v3/emails?includeStats=true`; emails returned
  without stats fall back to `/marketing/v3/emails/statistics/list` per email
  (capped). Counter names are normalized across both shapes; HubSpot's `open` /
  `click` counters are used as-is.
- **Campaign** is the email's `campaignName` (or campaign id when no name is
  returned); emails with no campaign group under "(no campaign)".
- **Thresholds are defaults, not law** — calibrate `--max-unsub-pct` and
  `--max-bounce-pct` to the portal's history before alerting on them.

## Layout

```
hubspot-email-performance-digest/
  SKILL.md
  scripts/
    email_digest.py # entry point: list emails + stats, rates, median baseline, outliers, roll-ups
    hs_common.py    # auth, HTTP+retry (shared helper)
```
