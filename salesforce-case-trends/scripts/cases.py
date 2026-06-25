#!/usr/bin/env python3
"""Day-over-day Salesforce Case trends + topic-classification worksheet.

Pulls Cases over a lookback window, buckets them into UTC calendar days, and
reports:

  1. Volume day over day  — recent day vs prior day (count + % delta), plus a
     per-day sparkline over the window.
  2. Structured shifts    — the biggest day-over-day movers in Type, Reason,
     Priority and Origin (where the change is coming from).
  3. Trending terms        — a stdlib keyword pass over Subject+Description that
     scores words/phrases by how much their per-case rate rose (a *hint*, not
     the answer).
  4. Classification worksheet — the raw Subject + Description for the recent and
     prior day, so the caller (Claude) can read them and group cases into real,
     semantic topics, then report which topics are trending.

Read-only (SOQL SELECTs). Standard library only. Auth via the `sf` CLI or
SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/cases.py --target-org snap-prod
  python3 scripts/cases.py --days 7                 # week of context, DoD on last 2 days
  python3 scripts/cases.py --date-field ClosedDate  # resolutions instead of inflow
"""

import argparse
import datetime as dt
from collections import Counter

from sf_common import SF, parse_sf_dt, soql_get
import topics

CASE_FIELDS = (
    "Id, CaseNumber, Subject, Description, Type, Reason, Status, Priority, "
    "Origin, IsClosed, CreatedDate, ClosedDate, Account.Name"
)
DIMENSIONS = [("Type", "Type"), ("Reason", "Reason"),
              ("Priority", "Priority"), ("Origin", "Origin")]


def sanitize(s, limit=None):
    s = " ".join((s or "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def day_key(rec, field):
    d = parse_sf_dt(rec.get(field))
    return d.astimezone(dt.timezone.utc).date().isoformat() if d else None


def breakdown(cases, field):
    c = Counter()
    for k in cases:
        c[k.get(field) or "(none)"] += 1
    return c


def movers(recent_c, prior_c, top=6):
    rows = []
    for k in set(recent_c) | set(prior_c):
        r, p = recent_c.get(k, 0), prior_c.get(k, 0)
        if r == p:
            continue
        rows.append((k, r, p, r - p))
    rows.sort(key=lambda x: (abs(x[3]), x[1]), reverse=True)
    return rows[:top]


def sparkbar(n, mx, width=24):
    return "█" * round(width * n / mx) if mx else ""


def case_blob(c):
    return f"{c.get('Subject') or ''}. {c.get('Description') or ''}"


def main():
    ap = argparse.ArgumentParser(description="Day-over-day Salesforce Case trends.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--days", type=int, default=2,
                    help="Lookback window in days (default 2 = true day-over-day; 7/14 add context).")
    ap.add_argument("--date-field", default="CreatedDate", choices=["CreatedDate", "ClosedDate"],
                    help="Bucket cases by this date (default CreatedDate = new-case inflow).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--where", default="",
                    help="Extra SOQL filter ANDed in, e.g. \"Origin='Web'\".")
    ap.add_argument("--top-terms", type=int, default=15, help="How many trending terms to show.")
    ap.add_argument("--max-cases", type=int, default=60,
                    help="Max cases per day in the classification worksheet (default 60).")
    ap.add_argument("--desc-chars", type=int, default=280,
                    help="Truncate each Description to N chars in the worksheet (default 280).")
    ap.add_argument("--spike-pct", type=float, default=25.0,
                    help="Flag the run as a volume spike at/above this %% day-over-day rise (default 25).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if volume spiked (for alert-only schedulers).")
    args = ap.parse_args()

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    df = args.date_field

    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.days)
    where = f"{df} >= {sf.soql_lit(cutoff)}"
    if df == "ClosedDate":
        where += " AND IsClosed = true"
    if args.where:
        where += f" AND ({args.where})"
    cases = sf.soql(f"SELECT {CASE_FIELDS} FROM Case WHERE {where} ORDER BY {df} DESC")

    # Bucket into UTC calendar days.
    by_day = {}
    for c in cases:
        k = day_key(c, df)
        if k:
            by_day.setdefault(k, []).append(c)
    days = sorted(by_day, reverse=True)  # newest first

    recent = by_day.get(days[0], []) if days else []
    prior = by_day.get(days[1], []) if len(days) > 1 else []
    rn, pn = len(recent), len(prior)
    delta_pct = ((rn - pn) / pn * 100.0) if pn else (100.0 if rn else 0.0)
    spiked = rn > pn and delta_pct >= args.spike_pct

    arrow = "▲" if rn > pn else ("▼" if rn < pn else "▬")
    now = dt.datetime.now(dt.timezone.utc)

    L = [f"# Salesforce Case day-over-day — {org_label}",
         f"_Window: last {args.days}d by {df} (UTC days) · generated {now:%Y-%m-%d %H:%M UTC} · "
         f"API v{sf.version} · {len(cases)} case(s)_\n"]

    if days:
        prior_lbl = days[1] if len(days) > 1 else "—"
        L.append(f"**{arrow} {delta_pct:+.0f}%** day over day — {rn} case(s) on {days[0]} "
                 f"vs {pn} on {prior_lbl}." + ("  ⚠️ spike" if spiked else ""))
    else:
        L.append("**No cases in window.**")
    L.append("")

    # 1. Per-day volume sparkline.
    if days:
        mx = max(len(by_day[d]) for d in days)
        L.append("## Volume by day\n")
        L.append("| Day (UTC) | Cases | |")
        L.append("|---|---:|---|")
        for d in days:
            n = len(by_day[d])
            L.append(f"| {d} | {n} | {sparkbar(n, mx)} |")
        L.append("")

    # 2. Structured day-over-day movers.
    if recent or prior:
        L.append("## Where the change is (day-over-day movers)\n")
        any_mover = False
        for label, field in DIMENSIONS:
            mv = movers(breakdown(recent, field), breakdown(prior, field))
            if not mv:
                continue
            any_mover = True
            L.append(f"**{label}**\n")
            L.append("| Value | Recent | Prior | Δ |")
            L.append("|---|---:|---:|---:|")
            for k, r, p, d in mv:
                L.append(f"| {sanitize(str(k))} | {r} | {p} | {d:+d} |")
            L.append("")
        if not any_mover:
            L.append("_No day-over-day change in Type / Reason / Priority / Origin._\n")

    # 3. Trending terms (quantitative hint).
    if recent:
        rows = topics.trending([case_blob(c) for c in recent],
                               [case_blob(c) for c in prior], top=args.top_terms)
        L.append("## Trending terms (keyword pass — a hint, classify semantically below)\n")
        if rows:
            L.append("| Term | Recent | Prior | New? |")
            L.append("|---|---:|---:|---|")
            for term, rc, pc, _score, is_new in rows:
                L.append(f"| {term} | {rc} | {pc} | {'🆕' if is_new else ''} |")
        else:
            L.append("_Not enough text to surface rising terms._")
        L.append("")

    # 4. Classification worksheet — raw text for semantic topic grouping.
    L.append("## Cases for classification")
    L.append("_Read Subject + Description below and group into coherent topics by **Description**, "
             "then report which topics are trending day over day (recent vs prior). "
             "Lead with the biggest risers and any brand-new topic._\n")
    for label, day, bucket in (("Recent", days[0] if days else None, recent),
                               ("Prior", days[1] if len(days) > 1 else None, prior)):
        if not bucket:
            continue
        shown = bucket[: args.max_cases]
        more = len(bucket) - len(shown)
        L.append(f"### {label} day — {day} ({len(bucket)} case(s)"
                 + (f", showing {len(shown)}" if more > 0 else "") + ")\n")
        L.append("| Case | Pri | Status | Type | Reason | Subject — Description |")
        L.append("|---|---|---|---|---|---|")
        for c in shown:
            blob = sanitize(f"{c.get('Subject') or '(no subject)'} — {c.get('Description') or ''}",
                            args.desc_chars)
            L.append(f"| {c.get('CaseNumber','—')} | {c.get('Priority') or '—'} "
                     f"| {c.get('Status') or '—'} | {c.get('Type') or '—'} "
                     f"| {c.get('Reason') or '—'} | {blob} |")
        if more > 0:
            L.append(f"\n_+{more} more case(s) not shown (raise --max-cases)._")
        L.append("")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Case trends — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and spiked:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
