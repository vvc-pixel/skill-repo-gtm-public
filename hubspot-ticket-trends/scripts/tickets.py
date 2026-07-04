#!/usr/bin/env python3
"""Day-over-day HubSpot Ticket trends + topic-classification worksheet.

The HubSpot analog of salesforce-case-trends. Pulls Tickets over a window,
buckets them into UTC calendar days, and reports:

  1. Volume day over day  — recent day vs prior day (count + % delta) + sparkline.
  2. Structured shifts    — biggest day-over-day movers by pipeline stage,
     priority, and source.
  3. Trending terms        — a stdlib keyword pass over subject + content (a
     *hint*, not the answer).
  4. Classification worksheet — the raw subject + content for the recent and prior
     day, so the caller (Claude) can group tickets into real semantic topics.

Read-only. Standard library only. Auth via HUBSPOT_ACCESS_TOKEN (see hs_common.py).

Examples:
  python3 scripts/tickets.py
  python3 scripts/tickets.py --days 7
  python3 scripts/tickets.py --date-field hs_lastmodifieddate
"""

import argparse
import datetime as dt
from collections import Counter

from hs_common import HS, day_key, parse_hs_dt, owner_name
import topics

PROPS = ["subject", "content", "hs_pipeline", "hs_pipeline_stage", "hs_ticket_priority",
         "source_type", "createdate", "hs_lastmodifieddate", "hubspot_owner_id"]
# (label, property) dimensions for the structured-mover pass.
DIMENSIONS = [("Pipeline stage", "hs_pipeline_stage"),
              ("Priority", "hs_ticket_priority"),
              ("Source", "source_type")]


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def breakdown(bucket, prop):
    c = Counter()
    for t in bucket:
        c[t.get("properties", {}).get(prop) or "(none)"] += 1
    return c


def movers(recent_c, prior_c, top=6):
    rows = []
    for k in set(recent_c) | set(prior_c):
        r, p = recent_c.get(k, 0), prior_c.get(k, 0)
        if r != p:
            rows.append((k, r, p, r - p))
    rows.sort(key=lambda x: (abs(x[3]), x[1]), reverse=True)
    return rows[:top]


def sparkbar(n, mx, width=24):
    return "█" * round(width * n / mx) if mx else ""


def blob(t):
    p = t.get("properties", {})
    return f"{p.get('subject') or ''}. {p.get('content') or ''}"


def main():
    ap = argparse.ArgumentParser(description="Day-over-day HubSpot Ticket trends.")
    ap.add_argument("--days", type=int, default=2,
                    help="Lookback window in days (default 2 = true day-over-day; 7/14 add context).")
    ap.add_argument("--date-field", default="createdate",
                    choices=["createdate", "hs_lastmodifieddate"],
                    help="Bucket tickets by this date (default createdate = inflow).")
    ap.add_argument("--pipeline", help="Restrict to a single ticket pipeline id (default all).")
    ap.add_argument("--top-terms", type=int, default=15, help="Trending terms to show (default 15).")
    ap.add_argument("--max-tickets", type=int, default=60,
                    help="Max tickets per day in the worksheet (default 60).")
    ap.add_argument("--desc-chars", type=int, default=280,
                    help="Truncate each content field in the worksheet (default 280).")
    ap.add_argument("--spike-pct", type=float, default=25.0,
                    help="Flag the run as a spike at/above this %% day-over-day rise (default 25).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if volume spiked (for alert-only schedulers).")
    args = ap.parse_args()

    hs = HS.connect()
    label = hs.portal_label()
    owners = hs.owners()
    pipelines = hs.pipeline_stages("tickets")
    df = args.date_field

    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.days)
    fg = [{"filters": [{"propertyName": df, "operator": "GTE",
                        "value": str(int(cutoff.timestamp() * 1000))}]}]
    if args.pipeline:
        fg[0]["filters"].append({"propertyName": "hs_pipeline", "operator": "EQ",
                                 "value": args.pipeline})
    tickets = hs.search("tickets", filter_groups=fg, properties=PROPS,
                        sorts=[{"propertyName": df, "direction": "DESCENDING"}])

    # Resolve stage ids -> labels for readability.
    stage_label = {}
    for p in pipelines.values():
        for sid, meta in p["stages"].items():
            stage_label[sid] = meta["label"]
    for t in tickets:
        pr = t.get("properties", {})
        sid = pr.get("hs_pipeline_stage")
        if sid in stage_label:
            pr["hs_pipeline_stage"] = stage_label[sid]

    by_day = {}
    for t in tickets:
        k = day_key(t.get("properties", {}).get(df))
        if k:
            by_day.setdefault(k, []).append(t)
    days = sorted(by_day, reverse=True)
    recent = by_day.get(days[0], []) if days else []
    prior = by_day.get(days[1], []) if len(days) > 1 else []
    rn, pn = len(recent), len(prior)
    delta_pct = ((rn - pn) / pn * 100.0) if pn else (100.0 if rn else 0.0)
    spiked = rn > pn and delta_pct >= args.spike_pct
    arrow = "▲" if rn > pn else ("▼" if rn < pn else "▬")
    now = dt.datetime.now(dt.timezone.utc)

    L = [f"# HubSpot Ticket day-over-day — {label}",
         f"_Window: last {args.days}d by {df} (UTC days) · generated {now:%Y-%m-%d %H:%M UTC} · "
         f"{len(tickets)} ticket(s)_\n"]
    if days:
        prior_lbl = days[1] if len(days) > 1 else "—"
        L.append(f"**{arrow} {delta_pct:+.0f}%** day over day — {rn} ticket(s) on {days[0]} "
                 f"vs {pn} on {prior_lbl}." + ("  ⚠️ spike" if spiked else ""))
    else:
        L.append("**No tickets in window.**")
    L.append("")

    if days:
        mx = max(len(by_day[d]) for d in days)
        L.append("## Volume by day\n")
        L.append("| Day (UTC) | Tickets | |")
        L.append("|---|---:|---|")
        for d in days:
            n = len(by_day[d])
            L.append(f"| {d} | {n} | {sparkbar(n, mx)} |")
        L.append("")

    if recent or prior:
        L.append("## Where the change is (day-over-day movers)\n")
        any_mover = False
        for lbl, prop in DIMENSIONS:
            mv = movers(breakdown(recent, prop), breakdown(prior, prop))
            if not mv:
                continue
            any_mover = True
            L.append(f"**{lbl}**\n")
            L.append("| Value | Recent | Prior | Δ |")
            L.append("|---|---:|---:|---:|")
            for k, r, p, d in mv:
                L.append(f"| {sanitize(str(k))} | {r} | {p} | {d:+d} |")
            L.append("")
        if not any_mover:
            L.append("_No day-over-day change in stage / priority / source._\n")

    if recent:
        rows = topics.trending([blob(t) for t in recent], [blob(t) for t in prior],
                               top=args.top_terms)
        L.append("## Trending terms (keyword pass — a hint, classify semantically below)\n")
        if rows:
            L.append("| Term | Recent | Prior | New? |")
            L.append("|---|---:|---:|---|")
            for term, rcount, pcount, _score, is_new in rows:
                L.append(f"| {term} | {rcount} | {pcount} | {'🆕' if is_new else ''} |")
        else:
            L.append("_Not enough text to surface rising terms._")
        L.append("")

    L.append("## Tickets for classification")
    L.append("_Read subject + content below and group into coherent topics, then report which "
             "topics are trending day over day (recent vs prior). Lead with the biggest risers "
             "and any brand-new topic._\n")
    for lbl, day, bucket in (("Recent", days[0] if days else None, recent),
                             ("Prior", days[1] if len(days) > 1 else None, prior)):
        if not bucket:
            continue
        shown = bucket[: args.max_tickets]
        more = len(bucket) - len(shown)
        L.append(f"### {lbl} day — {day} ({len(bucket)} ticket(s)"
                 + (f", showing {len(shown)}" if more > 0 else "") + ")\n")
        L.append("| Pri | Stage | Owner | Subject — Content |")
        L.append("|---|---|---|---|")
        for t in shown:
            p = t.get("properties", {})
            text = sanitize(f"{p.get('subject') or '(no subject)'} — {p.get('content') or ''}",
                            args.desc_chars)
            L.append(f"| {p.get('hs_ticket_priority') or '—'} | {p.get('hs_pipeline_stage') or '—'} "
                     f"| {sanitize(owner_name(owners, p.get('hubspot_owner_id')))} | {text} |")
        if more > 0:
            L.append(f"\n_+{more} more ticket(s) not shown (raise --max-tickets)._")
        L.append("")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Ticket trends — {html.escape(label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and spiked:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
