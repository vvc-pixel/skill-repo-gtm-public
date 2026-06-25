#!/usr/bin/env python3
"""Salesforce automation morning health check.

One run, one report, across independent collectors (Bulk API v2, Apex,
Platform Events). Each collector owns its own transport because the data
sources differ (jobs REST vs SOQL vs limits API); the orchestrator only
combines their sections under a single Needs-attention / All-clear banner.

Examples:
  python3 scripts/monitor.py                                   # all sources, default org, 24h
  python3 scripts/monitor.py --target-org snap-prod --hours 24
  python3 scripts/monitor.py --sources bulk                    # bulk only (old behavior)
  python3 scripts/monitor.py --sources apex,events --fail-exit # alert-only scheduler use
"""

import argparse
import datetime as dt
import sys

from sf_common import SF
import collect_bulk
import collect_apex
import collect_events

COLLECTORS = {"bulk": collect_bulk, "apex": collect_apex, "events": collect_events}


def to_html(md, org_label):
    import html
    return (f"<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Automation report — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "a{color:#58a6ff;}</style></head><body><pre>"
            f"{html.escape(md)}</pre></body></html>")


def main():
    ap = argparse.ArgumentParser(description="Daily Salesforce automation health check.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--hours", type=float, default=24, help="Lookback window in hours (default 24).")
    ap.add_argument("--sources", default="bulk,apex,events",
                    help="Comma list of collectors to run: bulk,apex,events (default all).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--kinds", default="ingest,query", help="Bulk: which job kinds (default ingest,query).")
    ap.add_argument("--max-error-samples", type=int, default=5, help="Bulk: distinct errors per failed job.")
    ap.add_argument("--bulk-results", action="store_true",
                    help="Bulk: download per-record failed + successful results for each terminal "
                         "ingest job (error samples, verified succeeded/created/updated/failed counts). "
                         "Expensive — off by default.")
    ap.add_argument("--event-threshold-pct", type=float, default=80.0,
                    help="Events: flag publish capacity at/above this %% used (default 80).")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if anything needs attention (for alert-only schedulers).")
    args = ap.parse_args()

    sources = [s.strip() for s in args.sources.split(",") if s.strip()]
    unknown = [s for s in sources if s not in COLLECTORS]
    if unknown:
        sys.exit(f"ERROR: unknown source(s): {', '.join(unknown)}. Valid: {', '.join(COLLECTORS)}")

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]

    cfg = {
        "kinds": [k.strip() for k in args.kinds.split(",") if k.strip()],
        "max_error_samples": args.max_error_samples,
        "bulk_results": args.bulk_results,
        "event_threshold_pct": args.event_threshold_pct,
    }

    sections, summaries, total_needs = [], [], 0
    for name in sources:
        try:
            res = COLLECTORS[name].collect(sf, args.hours, cfg)
        except Exception as e:
            sections.append(f"## {name.title()}\n\n_Collector errored: {e}_\n")
            summaries.append(f"{name}: ERROR")
            total_needs += 1
            continue
        sections.append(res["section_md"])
        summaries.append(res["summary"])
        total_needs += res["needs_attention"]

    now = dt.datetime.now(dt.timezone.utc)
    head = [f"# Salesforce automation morning report — {org_label}",
            f"_Window: last {args.hours:g}h · generated {now:%Y-%m-%d %H:%M UTC} · "
            f"API v{sf.version} · sources: {', '.join(sources)}_\n"]
    banner = "⚠️  Needs attention" if total_needs else "✅  All clear"
    head.append(f"**{banner}** — {total_needs} item(s) flagged.")
    for s in summaries:
        head.append(f"- {s}")
    head.append("")

    report = "\n".join(head) + "\n" + "\n".join(sections)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        open(args.html, "w").write(to_html(report, org_label))
    if args.fail_exit and total_needs:
        sys.exit(2)


if __name__ == "__main__":
    main()
