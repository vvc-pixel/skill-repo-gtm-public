#!/usr/bin/env python3
"""Day-over-day HubSpot rep-activity monitor (engagements).

The HubSpot analog of salesforce-activity-monitor. Reads engagement objects
(calls, emails, meetings, tasks — notes optional), buckets them into UTC days by
owner, and answers: **is customer-facing activity holding up, and did anyone go
dark?**

  1. Team volume day over day + per-day sparkline.
  2. Per-rep recent vs prior, biggest drops first, ⚠️ on anyone who went dark.
  3. Activity-kind movers (call / email / meeting / task).
  4. Optional subject worksheet (`--subjects`) for theming what reps are working on.

Read-only. Standard library only. Auth via HUBSPOT_ACCESS_TOKEN (see hs_common.py).

Examples:
  python3 scripts/engagements.py
  python3 scripts/engagements.py --days 7
  python3 scripts/engagements.py --kinds call,meeting --subjects
"""

import argparse
import datetime as dt
from collections import Counter, defaultdict

from hs_common import HS, day_key, owner_name

# kind -> (object api, subject/title property, extra properties)
KINDS = {
    "call": ("calls", "hs_call_title", ["hs_call_duration"]),
    "email": ("emails", "hs_email_subject", ["hs_email_direction"]),
    "meeting": ("meetings", "hs_meeting_title", []),
    "task": ("tasks", "hs_task_subject", []),
    "note": ("notes", None, []),
}


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def sparkbar(n, mx, width=24):
    return "█" * round(width * n / mx) if mx else ""


def movers(recent_c, prior_c, top=8):
    rows = []
    for k in set(recent_c) | set(prior_c):
        r, p = recent_c.get(k, 0), prior_c.get(k, 0)
        if r != p:
            rows.append((k, r, p, r - p))
    rows.sort(key=lambda x: (abs(x[3]), x[1]), reverse=True)
    return rows[:top]


def main():
    ap = argparse.ArgumentParser(description="Day-over-day HubSpot rep-activity monitor.")
    ap.add_argument("--days", type=int, default=2,
                    help="Lookback window in days (default 2 = true day-over-day; 7/14 add context).")
    ap.add_argument("--date-field", default="hs_createdate", choices=["hs_createdate", "hs_timestamp"],
                    help="Bucket by record creation (default = when logged) or hs_timestamp (activity time).")
    ap.add_argument("--kinds", default="call,email,meeting,task",
                    help="Engagement kinds: call,email,meeting,task,note (default all but note).")
    ap.add_argument("--dark-threshold", type=int, default=1,
                    help="Flag a rep 'went dark' if prior-day activity >= this and recent = 0 (default 1).")
    ap.add_argument("--drop-pct", type=float, default=40.0,
                    help="Flag the run if team volume fell at/below -this%% day over day (default 40).")
    ap.add_argument("--top-reps", type=int, default=25, help="Max reps in the per-rep table (default 25).")
    ap.add_argument("--subjects", action="store_true",
                    help="Add a per-rep worksheet of recent-day activity subjects/titles.")
    ap.add_argument("--max-subjects", type=int, default=12, help="Subjects per rep in the worksheet (default 12).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if anyone went dark, volume dropped or a kind could not be read.")
    args = ap.parse_args()

    hs = HS.connect()
    label = hs.portal_label()
    owners = hs.owners()
    df = args.date_field
    kinds = [k.strip().lower() for k in args.kinds.split(",") if k.strip() and k.strip() in KINDS]
    # From midnight, so the oldest day is whole and a fair comparison.
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = (now - dt.timedelta(days=args.days)).replace(hour=0, minute=0, second=0, microsecond=0)
    millis = str(int(cutoff.timestamp() * 1000))
    now_millis = str(int(now.timestamp() * 1000))  # hs_timestamp can be in the future (task due dates)

    records, notes = [], []
    for k in kinds:
        obj, subj_prop, extra = KINDS[k]
        props = [df, "hubspot_owner_id"] + ([subj_prop] if subj_prop else []) + extra
        try:
            fg = [{"filters": [{"propertyName": df, "operator": "GTE", "value": millis},
                               {"propertyName": df, "operator": "LTE", "value": now_millis}]}]
            res = hs.search(obj, filter_groups=fg, properties=props,
                            sorts=[{"propertyName": df, "direction": "DESCENDING"}])
        except Exception as e:
            notes.append(f"{k}: not readable ({str(e).splitlines()[0]})")
            continue
        for r in res:
            if r.get("properties", {}).get("hs_email_direction") == "INCOMING_EMAIL":
                continue  # a customer's reply is not rep activity
            r["_kind"] = k
            r["_subject_prop"] = subj_prop
            records.append(r)
    if len(notes) == len(kinds):  # nothing was read: never report that as "all clear"
        raise SystemExit("ERROR: no activity could be read. " + ("; ".join(notes) or "No valid --kinds."))

    by_day = defaultdict(list)
    for r in records:
        d = day_key(r.get("properties", {}).get(df))
        if d:
            by_day[d].append(r)
    days = sorted(by_day, reverse=True)
    recent = by_day.get(days[0], []) if days else []
    prior = by_day.get(days[1], []) if len(days) > 1 else []
    rn, pn = len(recent), len(prior)
    delta_pct = ((rn - pn) / pn * 100.0) if pn else 0.0
    dropped = pn > 0 and delta_pct <= -args.drop_pct

    def by_owner(bucket):
        c = Counter()
        for r in bucket:
            c[owner_name(owners, r.get("properties", {}).get("hubspot_owner_id"))] += 1
        return c
    rec_owner, pri_owner = by_owner(recent), by_owner(prior)
    # With a kind missing, a rep who looks dark may have been busy there.
    went_dark = [] if notes else sorted(
        [(o, pri_owner[o]) for o in pri_owner
         if o != owner_name(owners, None)  # "(unassigned)" is not a rep
         and pri_owner[o] >= args.dark_threshold and rec_owner.get(o, 0) == 0],
        key=lambda x: x[1], reverse=True)
    needs = len(went_dark) + (1 if dropped else 0)
    arrow = "▲" if rn > pn else ("▼" if rn < pn else "▬")

    L = [f"# HubSpot rep-activity day-over-day — {label}",
         f"_Window: last {args.days}d by {df} (UTC days) · generated {now:%Y-%m-%d %H:%M UTC} · "
         f"{len(records)} engagement(s) · kinds: {', '.join(kinds)}_\n"]
    banner = "⚠️  Needs attention" if needs else "⚠️  Incomplete" if notes else "✅  All clear"
    L.append(f"**{banner}** — " + ("went-dark check skipped" if notes else f"{len(went_dark)} rep(s) went dark")
             + (f", team volume {delta_pct:+.0f}% (drop)" if dropped else "") + ".")
    if pn:
        L.append(f"**{arrow} {delta_pct:+.0f}%** day over day — {rn} engagement(s) on {days[0]} "
                 f"vs {pn} on {days[1]}.")
    elif days:
        L.append(f"**{rn} engagement(s) on {days[0]}**, no earlier day with activity in the window to compare.")
    else:
        L.append("**No activity in window.**")
    for n in notes:
        L.append(f"- _{n}_")
    L.append("")

    if days:
        mx = max(len(by_day[d]) for d in days)
        L.append("## Volume by day\n")
        L.append("| Day (UTC) | Engagements | |")
        L.append("|---|---:|---|")
        for d in days:
            n = len(by_day[d])
            L.append(f"| {d} | {n} | {sparkbar(n, mx)} |")
        L.append("")

    if went_dark:
        L.append("## ⚠️ Went dark (had activity, now zero)\n")
        L.append("| Rep | Prior | Recent |")
        L.append("|---|---:|---:|")
        for o, p in went_dark:
            L.append(f"| {sanitize(o)} | {p} | 0 |")
        L.append("")

    if rec_owner or pri_owner:
        L.append("## Per-rep movement (recent vs prior)\n")
        L.append("| Rep | Recent | Prior | Δ |")
        L.append("|---|---:|---:|---:|")
        rows = [(o, rec_owner.get(o, 0), pri_owner.get(o, 0),
                 rec_owner.get(o, 0) - pri_owner.get(o, 0)) for o in set(rec_owner) | set(pri_owner)]
        rows.sort(key=lambda x: (x[3], -x[1]))
        for o, r, p, d in rows[: args.top_reps]:
            flag = " ⚠️" if (o, p) in went_dark else ""
            L.append(f"| {sanitize(o)}{flag} | {r} | {p} | {d:+d} |")
        if len(rows) > args.top_reps:
            L.append(f"\n_+{len(rows) - args.top_reps} more rep(s) (raise --top-reps)._")
        L.append("")

    if recent or prior:
        def by_kind(bucket):
            return Counter(r.get("_kind") for r in bucket)
        mv = movers(by_kind(recent), by_kind(prior))
        L.append("## Activity-kind movers (day-over-day)\n")
        if mv:
            L.append("| Kind | Recent | Prior | Δ |")
            L.append("|---|---:|---:|---:|")
            for k, r, p, d in mv:
                L.append(f"| {k} | {r} | {p} | {d:+d} |")
        else:
            L.append("_No day-over-day change in activity mix._")
        L.append("")

    if args.subjects and recent:
        L.append("## Recent-day activity subjects (for theming)")
        L.append("_Read the subjects per rep and summarize what the team is working on — recurring "
                 "accounts, deal pushes, follow-ups, prospecting bursts._\n")
        per = defaultdict(list)
        for r in recent:
            per[owner_name(owners, r.get("properties", {}).get("hubspot_owner_id"))].append(r)
        for o in sorted(per, key=lambda x: len(per[x]), reverse=True):
            items = per[o][: args.max_subjects]
            L.append(f"**{sanitize(o)}** ({len(per[o])})")
            for r in items:
                sp = r.get("_subject_prop")
                subj = sanitize((r.get("properties", {}).get(sp) if sp else None) or "(no subject)", 120)
                L.append(f"- [{r.get('_kind')}] {subj}")
            if len(per[o]) > len(items):
                L.append(f"- _+{len(per[o]) - len(items)} more…_")
            L.append("")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Rep activity — {html.escape(label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and (needs or notes):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
