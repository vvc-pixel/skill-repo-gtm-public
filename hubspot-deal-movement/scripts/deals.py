#!/usr/bin/env python3
"""Day-over-day HubSpot deal-pipeline movement, using property change history.

HubSpot tracks per-property change history, so this reads what *moved* rather than
just current state: new deals, stage progressions/regressions, closed-won / lost,
amount changes, and close-date push-outs — bucketed into UTC days and reported
recent day vs prior day, risk (regressions / losses / slips) first.

  1. Search deals modified in the window (createdate/lastmodified).
  2. Batch-read their dealstage / amount / closedate change history.
  3. Classify each change event by day using the pipeline's stage ordering.

Read-only. Standard library only. Auth via HUBSPOT_ACCESS_TOKEN (see hs_common.py).

Examples:
  python3 scripts/deals.py
  python3 scripts/deals.py --days 7
  python3 scripts/deals.py --pipeline default
"""

import argparse
import datetime as dt
from collections import Counter, defaultdict

from hs_common import HS, day_key, parse_hs_dt, owner_name

PROPS = ["dealname", "dealstage", "pipeline", "amount", "closedate",
         "createdate", "hs_lastmodifieddate", "hubspot_owner_id"]
HIST = ["dealstage", "amount", "closedate"]

# Risk-side event kinds (what a rep/manager wants flagged first).
RISK = {"regressed", "lost", "slip"}


def fmt_amount(v):
    try:
        return f"{float(v):,.0f}"
    except (TypeError, ValueError):
        return "—"


def changes(history, cutoff):
    """From a newest-first history list, yield (ts, old, new) for changes in window."""
    for i, e in enumerate(history):
        ts = e.get("timestamp")
        d = parse_hs_dt(ts)
        if d is None or d < cutoff:
            continue
        new = e.get("value")
        old = history[i + 1].get("value") if i + 1 < len(history) else None
        if old is None or old == new:
            continue
        yield ts, old, new


def stage_meta(pipelines, pipe_id, stage_id):
    for pid in [str(pipe_id), *pipelines]:  # the deal's own pipeline first
        st = pipelines.get(pid, {}).get("stages", {})
        if stage_id in st:
            return {**st[stage_id], "pipe": pid}
    return {"label": stage_id, "order": 0, "closed": False, "won": False, "pipe": None}


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def sparkbar(n, mx, width=24):
    return "█" * round(width * n / mx) if mx else ""


def main():
    ap = argparse.ArgumentParser(description="Day-over-day HubSpot deal-pipeline movement.")
    ap.add_argument("--days", type=int, default=2,
                    help="Lookback window in complete UTC days, not counting today (default 2 = true day-over-day; 7/14 add context).")
    ap.add_argument("--pipeline", help="Restrict to a single pipeline id (default all).")
    ap.add_argument("--max-deals", type=int, default=10000,
                    help="Cap deals scanned (HubSpot search hard-caps at 10000).")
    ap.add_argument("--list-rows", type=int, default=25, help="Rows per detail table (default 25).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if any risk event (regression/loss/slip) occurred on the recent day.")
    args = ap.parse_args()

    hs = HS.connect()
    label = hs.portal_label()
    owners = hs.owners()
    pipelines = hs.pipeline_stages("deals")

    # Whole UTC days only: a part-finished today would hide yesterday's losses.
    today = dt.datetime.now(dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff = today - dt.timedelta(days=args.days)
    fg = [{"filters": [{"propertyName": "hs_lastmodifieddate", "operator": "GTE",
                        "value": str(int(cutoff.timestamp() * 1000))}]}]
    if args.pipeline:
        fg[0]["filters"].append({"propertyName": "pipeline", "operator": "EQ",
                                 "value": args.pipeline})
    deals = hs.search("deals", filter_groups=fg, properties=PROPS,
                      sorts=[{"propertyName": "hs_lastmodifieddate", "direction": "DESCENDING"}],
                      max_records=args.max_deals)

    hist_by_id = {}
    if deals:
        for r in hs.batch_read("deals", [d["id"] for d in deals], properties_with_history=HIST):
            hist_by_id[r["id"]] = r.get("propertiesWithHistory", {})

    # Build a flat list of movement events tagged by UTC day.
    events = []  # {day, kind, deal, detail}
    for d in deals:
        p = d.get("properties", {})
        did, name = d["id"], p.get("dealname") or "(unnamed)"
        own = owner_name(owners, p.get("hubspot_owner_id"))
        pipe = p.get("pipeline")
        h = hist_by_id.get(did, {})

        # New deal (by createdate).
        cd = day_key(p.get("createdate"))
        if cd and parse_hs_dt(p.get("createdate")) >= cutoff:
            events.append({"day": cd, "kind": "new", "deal": name, "owner": own,
                           "detail": f"{stage_meta(pipelines, pipe, p.get('dealstage')).get('label','?')}",
                           "amount": p.get("amount")})

        # Stage transitions.
        for ts, old, new in changes(h.get("dealstage", []), cutoff):
            om, nm = stage_meta(pipelines, pipe, old), stage_meta(pipelines, pipe, new)
            if nm["closed"] and nm["won"]:
                kind = "won"
            elif nm["closed"] and not nm["won"]:
                kind = "lost"
            elif om["pipe"] is None or om["pipe"] != nm["pipe"]:
                kind = "moved"  # deleted stage or another pipeline: order can't give a direction
            elif om["closed"] and not om["won"]:
                kind = "reopened"
            elif nm["order"] > om["order"]:
                kind = "advanced"
            elif nm["order"] < om["order"]:
                kind = "regressed"
            else:
                continue
            events.append({"day": day_key(ts), "kind": kind, "deal": name, "owner": own,
                           "detail": f"{om['label']} → {nm['label']}", "amount": p.get("amount")})

        # Amount changes.
        for ts, old, new in changes(h.get("amount", []), cutoff):
            try:
                delta = float(new or 0) - float(old or 0)
            except ValueError:
                continue
            if delta == 0:
                continue
            events.append({"day": day_key(ts), "kind": "amount_up" if delta > 0 else "amount_down",
                           "deal": name, "owner": own,
                           "detail": f"{fmt_amount(old)} → {fmt_amount(new)} ({delta:+,.0f})"})

        # Close-date moves.
        for ts, old, new in changes(h.get("closedate", []), cutoff):
            od, ndd = parse_hs_dt(old), parse_hs_dt(new)
            if od is None or ndd is None:
                continue
            kind = "slip" if ndd > od else "pull_in"
            events.append({"day": day_key(ts), "kind": kind, "deal": name, "owner": own,
                           "detail": f"{od.date()} → {ndd.date()}"})

    # Bucket by day.
    events = [e for e in events if e["day"] < today.date().isoformat()]
    by_day = defaultdict(list)
    for e in events:
        by_day[e["day"]].append(e)
    days = sorted(by_day, reverse=True)
    recent = by_day.get(days[0], []) if days else []
    prior = by_day.get(days[1], []) if len(days) > 1 else []

    def kinds(bucket):
        c = Counter(e["kind"] for e in bucket)
        return c
    rc, pc = kinds(recent), kinds(prior)
    risk_recent = sum(rc.get(k, 0) for k in RISK)

    now = dt.datetime.now(dt.timezone.utc)
    L = [f"# HubSpot deal movement — {label}",
         f"_Window: last {args.days} complete UTC day(s) · generated {now:%Y-%m-%d %H:%M UTC} · "
         f"{len(deals)} deal(s) touched · {len(events)} movement event(s)_\n"]
    banner = "⚠️  Risk movement" if risk_recent else "✅  No risk movement"
    L.append(f"**{banner}** — {rc.get('regressed',0)} regressed, {rc.get('lost',0)} lost, "
             f"{rc.get('slip',0)} pushed out (recent day).")
    if days:
        L.append(f"\nRecent day **{days[0]}**: +{rc.get('new',0)} new · ▲{rc.get('advanced',0)} advanced "
                 f"· 🏆{rc.get('won',0)} won · ▼{rc.get('regressed',0)} regressed · ✖{rc.get('lost',0)} lost.")
    else:
        L.append("\n**No deal movement in window.**")
    L.append("")

    # Summary matrix.
    if days:
        L.append("## Movement by kind (day-over-day)\n")
        L.append("| Kind | Recent | Prior | Δ |")
        L.append("|---|---:|---:|---:|")
        order = ["new", "advanced", "won", "regressed", "lost", "reopened", "moved", "slip", "pull_in",
                 "amount_up", "amount_down"]
        pretty = {"new": "🆕 New", "advanced": "▲ Advanced", "won": "🏆 Won",
                  "regressed": "▼ Regressed", "lost": "✖ Lost",
                  "reopened": "↩ Reopened", "moved": "↔ Moved (no direction)", "slip": "⏳ Close pushed out",
                  "pull_in": "⏩ Close pulled in", "amount_up": "＋ Amount up",
                  "amount_down": "－ Amount down"}
        for k in order:
            r, pr = rc.get(k, 0), pc.get(k, 0)
            if r or pr:
                L.append(f"| {pretty[k]} | {r} | {pr} | {r - pr:+d} |")
        L.append("")

    def table(title, kinds_set, cols=("deal", "detail", "owner")):
        rows = [e for e in recent if e["kind"] in kinds_set]
        if not rows:
            return
        L.append(f"## {title} — recent day ({len(rows)})\n")
        head = {"deal": "Deal", "detail": "Change", "owner": "Owner", "amount": "Amount"}
        L.append("| " + " | ".join(head[c] for c in cols) + " |")
        L.append("|" + "---|" * len(cols))
        for e in rows[: args.list_rows]:
            cells = []
            for c in cols:
                v = fmt_amount(e.get("amount")) if c == "amount" else e.get(c, "—")
                cells.append(sanitize(v, 60))
            L.append("| " + " | ".join(cells) + " |")
        if len(rows) > args.list_rows:
            L.append(f"\n_+{len(rows) - args.list_rows} more._")
        L.append("")

    # Risk first, then the good news.
    table("⚠️ Slipped / regressed / lost", {"regressed", "lost", "slip"})
    table("🆕 New deals", {"new"}, cols=("deal", "amount", "owner"))
    table("▲ Advanced / won", {"advanced", "won"}, cols=("deal", "detail", "amount", "owner"))
    table("↩ Reopened / moved", {"reopened", "moved"})
    table("Amount changes", {"amount_up", "amount_down"})

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Deal movement — {html.escape(label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and risk_recent:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
