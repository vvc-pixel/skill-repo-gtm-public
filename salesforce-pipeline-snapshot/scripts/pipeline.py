#!/usr/bin/env python3
"""Salesforce open-pipeline snapshot (point-in-time dashboard).

Where the pipeline *stands* right now — the companion to deal/opportunity
movement (which is what *changed*). Pulls open Opportunities and rolls them up:

  * Headline   — open count, total value, weighted value, average deal size.
  * By stage   — count / value / weighted, in pipeline stage order.
  * By close month — how the pipeline lands over the coming months.
  * By owner   — top owners by weighted pipeline.
  * By forecast category — Pipeline / Best Case / Commit rollup.
  * Aging      — open opps bucketed by age, plus a stale-deal count.
  * Coverage   — total open vs a --target you pass (coverage ratio + gap).

Read-only (SOQL SELECTs). Standard library only. Auth via the `sf` CLI or
SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/pipeline.py --target-org snap-prod
  python3 scripts/pipeline.py --quarter --target 2500000
  python3 scripts/pipeline.py --where "Owner.UserRole.Name='AE West'"
"""

import argparse
import datetime as dt
from collections import defaultdict

from sf_common import SF, parse_sf_dt, soql_get

OPP_FIELDS = ("Id, Name, StageName, Amount, CloseDate, Probability, "
              "ForecastCategoryName, ExpectedRevenue, Type, CreatedDate, "
              "LastActivityDate, OwnerId, Owner.Name")
AGE_BUCKETS = [("< 30d", 0), ("30–60d", 30), ("60–90d", 60), ("90–180d", 90), ("> 180d", 180)]


def money(v):
    return f"{v:,.0f}"


def days_since(rec, field, now):
    d = parse_sf_dt(rec.get(field))
    return (now - d).days if d else None


def stage_order_probs(sf):
    """Best-effort: (order_index_by_stage, default_probability_by_stage)."""
    try:
        rows = sf.soql("SELECT MasterLabel, SortOrder, DefaultProbability "
                       "FROM OpportunityStage WHERE IsActive = true ORDER BY SortOrder")
    except Exception:
        return {}, {}
    order = {r["MasterLabel"]: i for i, r in enumerate(rows)}
    probs = {r["MasterLabel"]: (r.get("DefaultProbability") or 0) for r in rows}
    return order, probs


def weighted(o, probs):
    er = o.get("ExpectedRevenue")
    if isinstance(er, (int, float)):
        return float(er)
    amt = o.get("Amount") or 0
    p = o.get("Probability")
    if p is None:
        p = probs.get(o.get("StageName"), 0)
    return (amt or 0) * (p or 0) / 100.0


def bar(v, mx, width=20):
    return "█" * round(width * v / mx) if mx else ""


def main():
    ap = argparse.ArgumentParser(description="Salesforce open-pipeline snapshot dashboard.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--where", default="", help="Extra SOQL filter ANDed in, e.g. \"Type='New Business'\".")
    ap.add_argument("--quarter", action="store_true",
                    help="Restrict to opps closing in the current calendar quarter.")
    ap.add_argument("--target", type=float, default=0,
                    help="Pipeline goal/quota to compute coverage against (default 0 = skip coverage).")
    ap.add_argument("--min-coverage", type=float, default=0,
                    help="With --fail-exit, exit non-zero if coverage ratio falls below this (e.g. 3.0).")
    ap.add_argument("--stale-days", type=int, default=30,
                    help="Open opp with no activity in this many days counts as stale (default 30).")
    ap.add_argument("--top-owners", type=int, default=20, help="Rows in the by-owner table (default 20).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if coverage < --min-coverage (alert-only schedulers).")
    args = ap.parse_args()

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    now = dt.datetime.now(dt.timezone.utc)

    where = "IsClosed = false"
    if args.quarter:
        q0_month = ((now.month - 1) // 3) * 3 + 1
        start = dt.date(now.year, q0_month, 1)
        end_month = q0_month + 3
        end = dt.date(now.year + (end_month > 12), (end_month - 1) % 12 + 1, 1)
        where += f" AND CloseDate >= {start.isoformat()} AND CloseDate < {end.isoformat()}"
    if args.where:
        where += f" AND ({args.where})"

    opps = sf.soql(f"SELECT {OPP_FIELDS} FROM Opportunity WHERE {where}")
    order, probs = stage_order_probs(sf)

    total_amt = sum((o.get("Amount") or 0) for o in opps)
    total_wt = sum(weighted(o, probs) for o in opps)
    n = len(opps)
    avg = total_amt / n if n else 0
    coverage = (total_amt / args.target) if args.target else None

    L = [f"# Salesforce pipeline snapshot — {org_label}",
         f"_Generated {now:%Y-%m-%d %H:%M UTC} · API v{sf.version}"
         + (" · current quarter" if args.quarter else "") + f" · {n} open opp(s)_\n"]
    L.append(f"**Open pipeline: {money(total_amt)}** · weighted **{money(total_wt)}** · "
             f"avg deal {money(avg)} · {n} open.")
    if coverage is not None:
        gap = args.target - total_amt
        state = "✅" if coverage >= (args.min_coverage or 1) else "⚠️"
        L.append(f"\n{state} **Coverage {coverage:.2f}×** against target {money(args.target)} "
                 + (f"— gap {money(gap)} to cover." if gap > 0 else "— target covered."))
    L.append("")

    if not opps:
        L.append("_No open opportunities in scope._")
        report = "\n".join(L)
        print(report)
        if args.out:
            open(args.out, "w").write(report)
        return

    # By stage (pipeline order).
    by_stage = defaultdict(lambda: [0, 0.0, 0.0])
    for o in opps:
        s = by_stage[o.get("StageName") or "(none)"]
        s[0] += 1
        s[1] += o.get("Amount") or 0
        s[2] += weighted(o, probs)
    stages = sorted(by_stage, key=lambda s: (order.get(s, 999), -by_stage[s][1]))
    mx = max(v[1] for v in by_stage.values()) or 1
    L.append("## By stage\n")
    L.append("| Stage | Opps | Value | Weighted | |")
    L.append("|---|---:|---:|---:|---|")
    for s in stages:
        c, amt, wt = by_stage[s]
        L.append(f"| {s} | {c} | {money(amt)} | {money(wt)} | {bar(amt, mx)} |")
    L.append("")

    # By close month.
    by_month = defaultdict(lambda: [0, 0.0])
    for o in opps:
        cd = (o.get("CloseDate") or "")[:7] or "(no date)"
        by_month[cd][0] += 1
        by_month[cd][1] += o.get("Amount") or 0
    L.append("## By close month\n")
    L.append("| Month | Opps | Value |")
    L.append("|---|---:|---:|")
    for m in sorted(by_month):
        c, amt = by_month[m]
        L.append(f"| {m} | {c} | {money(amt)} |")
    L.append("")

    # By forecast category.
    by_fc = defaultdict(lambda: [0, 0.0, 0.0])
    for o in opps:
        fc = by_fc[o.get("ForecastCategoryName") or "(none)"]
        fc[0] += 1
        fc[1] += o.get("Amount") or 0
        fc[2] += weighted(o, probs)
    if len(by_fc) > 1 or "(none)" not in by_fc:
        L.append("## By forecast category\n")
        L.append("| Category | Opps | Value | Weighted |")
        L.append("|---|---:|---:|---:|")
        for fc in sorted(by_fc, key=lambda x: -by_fc[x][1]):
            c, amt, wt = by_fc[fc]
            L.append(f"| {fc} | {c} | {money(amt)} | {money(wt)} |")
        L.append("")

    # By owner (top by weighted).
    by_owner = defaultdict(lambda: [0, 0.0, 0.0])
    for o in opps:
        ow = by_owner[soql_get(o, "Owner.Name")]
        ow[0] += 1
        ow[1] += o.get("Amount") or 0
        ow[2] += weighted(o, probs)
    owners = sorted(by_owner, key=lambda x: -by_owner[x][2])
    L.append(f"## By owner (top {args.top_owners} by weighted)\n")
    L.append("| Owner | Opps | Value | Weighted |")
    L.append("|---|---:|---:|---:|")
    for ow in owners[: args.top_owners]:
        c, amt, wt = by_owner[ow]
        L.append(f"| {ow} | {c} | {money(amt)} | {money(wt)} |")
    if len(owners) > args.top_owners:
        L.append(f"\n_+{len(owners) - args.top_owners} more owner(s)._")
    L.append("")

    # Aging + stale.
    counts = {name: 0 for name, _ in AGE_BUCKETS}
    stale = 0
    for o in opps:
        age = days_since(o, "CreatedDate", now)
        if age is not None:
            lbl = AGE_BUCKETS[0][0]
            for name, lo in AGE_BUCKETS:
                if age >= lo:
                    lbl = name
            counts[lbl] += 1
        la = days_since(o, "LastActivityDate", now)
        if la is None or la >= args.stale_days:
            stale += 1
    mxc = max(counts.values()) or 1
    L.append("## Aging (by age in pipeline)\n")
    L.append("| Age | Opps | |")
    L.append("|---|---:|---|")
    for name, _lo in AGE_BUCKETS:
        c = counts[name]
        L.append(f"| {name} | {c} | {'█' * round(20 * c / mxc)} |")
    L.append(f"\n_{stale} open opp(s) ({stale/n*100:.0f}%) have no activity in {args.stale_days}+ days._\n")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Pipeline snapshot — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and args.min_coverage and coverage is not None and coverage < args.min_coverage:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
