#!/usr/bin/env python3
"""Salesforce org-limits / platform-capacity dashboard.

Reads the org's `/limits` REST resource and reports every governor limit as
used / max / % used, sorted worst-first, with a ⚠️ Needs-attention / ✅ All-clear
banner when anything is near its cap. This is the "is the platform about to hit a
wall" morning check — API requests, data/file storage, async Apex, bulk jobs,
email, platform events, and the rest.

Read-only (a single GET). Standard library only. Auth via the `sf` CLI or
SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/limits.py --target-org snap-prod
  python3 scripts/limits.py --threshold-pct 75 --only-flagged
  python3 scripts/limits.py --fail-exit            # alert-only scheduler use
"""

import argparse
import datetime as dt

from sf_common import SF

# Friendlier labels for the noisiest/most-watched keys (others pass through raw).
FRIENDLY = {
    "DailyApiRequests": "REST/SOAP API calls (daily)",
    "DailyBulkApiBatches": "Bulk API v1 batches (daily)",
    "DailyBulkV2QueryJobs": "Bulk API v2 query jobs (daily)",
    "DailyAsyncApexExecutions": "Async Apex executions (daily)",
    "DailyAsyncApexTests": "Async Apex tests (daily)",
    "DataStorageMB": "Data storage (MB)",
    "FileStorageMB": "File storage (MB)",
    "SingleEmail": "Single emails (daily)",
    "MassEmail": "Mass emails (daily)",
    "DailyWorkflowEmails": "Workflow emails (daily)",
    "HourlyODataCallout": "OData callouts (hourly)",
    "DailyStandardVolumePlatformEvents": "Platform events — standard (daily)",
    "DailyDeliveredPlatformEvents": "Platform events — delivered (daily)",
    "PermissionSets": "Permission sets",
    "DailyGenericStreamingApiEvents": "Generic streaming events (daily)",
}


def sparkbar(pct, width=20):
    return "█" * round(width * min(pct, 100) / 100)


def main():
    ap = argparse.ArgumentParser(description="Salesforce org-limits / capacity dashboard.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--threshold-pct", type=float, default=80.0,
                    help="Flag any limit at/above this %% used (default 80).")
    ap.add_argument("--warn-pct", type=float, default=60.0,
                    help="Mark (but don't flag) limits at/above this %% used (default 60).")
    ap.add_argument("--only-flagged", action="store_true",
                    help="Show only limits at/above the threshold (hide the healthy ones).")
    ap.add_argument("--min-max", type=float, default=0,
                    help="Skip limits whose Max is below this (hide tiny/irrelevant caps).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if any limit is at/above the threshold (alert-only schedulers).")
    args = ap.parse_args()

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    data = sf.get_json(f"/services/data/v{sf.version}/limits/")

    rows = []  # (key, label, used, mx, pct)
    for key, val in data.items():
        if not isinstance(val, dict) or "Max" not in val or "Remaining" not in val:
            continue
        mx = val.get("Max") or 0
        rem = val.get("Remaining") or 0
        if mx < args.min_max:
            continue
        used = mx - rem
        pct = (used / mx * 100.0) if mx else 0.0
        rows.append((key, FRIENDLY.get(key, key), used, mx, pct))

    rows.sort(key=lambda r: r[4], reverse=True)
    flagged = [r for r in rows if r[4] >= args.threshold_pct]
    warned = [r for r in rows if args.warn_pct <= r[4] < args.threshold_pct]
    now = dt.datetime.now(dt.timezone.utc)

    L = [f"# Salesforce org limits — {org_label}",
         f"_Generated {now:%Y-%m-%d %H:%M UTC} · API v{sf.version} · {len(rows)} limit(s) · "
         f"threshold {args.threshold_pct:g}%_\n"]
    banner = "⚠️  Needs attention" if flagged else "✅  All clear"
    L.append(f"**{banner}** — {len(flagged)} limit(s) at/above {args.threshold_pct:g}%, "
             f"{len(warned)} in the {args.warn_pct:g}–{args.threshold_pct:g}% warn band.\n")

    if flagged:
        L.append("## ⚠️ At or above threshold\n")
        L.append("| Limit | Used | Max | % | |")
        L.append("|---|---:|---:|---:|---|")
        for _k, lbl, used, mx, pct in flagged:
            L.append(f"| {lbl} | {used:,} | {mx:,} | {pct:.0f}% | {sparkbar(pct)} |")
        L.append("")

    show = rows if not args.only_flagged else []
    if show:
        L.append("## All limits (worst first)\n")
        L.append("| Limit | Used | Max | % | |")
        L.append("|---|---:|---:|---:|---|")
        for _k, lbl, used, mx, pct in show:
            mark = " ⚠️" if pct >= args.threshold_pct else (" ·" if pct >= args.warn_pct else "")
            L.append(f"| {lbl}{mark} | {used:,} | {mx:,} | {pct:.0f}% | {sparkbar(pct)} |")
        L.append("")
    elif args.only_flagged and not flagged:
        L.append("_Nothing at or above the threshold._\n")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Org limits — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and flagged:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
