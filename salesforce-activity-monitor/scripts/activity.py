#!/usr/bin/env python3
"""Day-over-day Salesforce rep-activity monitor (Tasks + Events).

Answers one question every morning: **is the team's customer-facing activity
holding up, and did anyone go dark?** Reads the standard **Task** and **Event**
SObjects, buckets them into UTC calendar days, and reports:

  1. Team volume day over day  — recent day vs prior day (count + % delta), plus
     a per-day sparkline over the window.
  2. Per-rep movement          — each owner's recent vs prior activity, biggest
     drops first, with a ⚠️ on anyone who went dark (had activity, now zero).
  3. Activity-kind movers       — where the change is by kind (Call / Email /
     Meeting / Task), like the case-trends structured movers.
  4. Optional subject worksheet — raw activity subjects per rep (`--subjects`) so
     the caller (Claude) can read what the team is actually working on.

Mirrors salesforce-automation-monitor's banner: leads with a Needs-attention /
All-clear line so a scheduled run is glanceable. Read-only (SOQL SELECTs).
Standard library only. Auth via the `sf` CLI or SF_ACCESS_TOKEN/SF_INSTANCE_URL
(see sf_common.py).

Examples:
  python3 scripts/activity.py --target-org snap-prod
  python3 scripts/activity.py --days 7                  # week of context, DoD on last 2 days
  python3 scripts/activity.py --date-field ActivityDate # by due/logged date, not created
  python3 scripts/activity.py --subjects                # add the per-rep subject worksheet
"""

import argparse
import datetime as dt
from collections import Counter, defaultdict

from sf_common import SF, parse_sf_dt, soql_get

# Desired fields per object; intersected with what the org actually exposes so a
# trimmed-down or permission-restricted profile degrades instead of erroring.
TASK_FIELDS = ["Id", "Subject", "OwnerId", "Owner.Name", "Status", "Priority",
               "ActivityDate", "CreatedDate", "TaskSubtype", "Type", "IsClosed",
               "CallDurationInSeconds", "WhoId", "WhatId"]
EVENT_FIELDS = ["Id", "Subject", "OwnerId", "Owner.Name", "ActivityDate",
                "CreatedDate", "DurationInMinutes", "Type", "IsAllDayEvent",
                "WhoId", "WhatId"]


def available_fields(sf, sobject):
    """Field API names the running user can see on an SObject (empty set if N/A)."""
    try:
        d = sf.get_json(f"/services/data/v{sf.version}/sobjects/{sobject}/describe")
        fields = d.get("fields", [])
        # Include relationship names (Owner, Who, What) so dotted fields like
        # Owner.Name survive selectable(); describe only lists OwnerId etc.
        return ({f["name"] for f in fields}
                | {f["relationshipName"] for f in fields if f.get("relationshipName")})
    except Exception:
        return set()


def selectable(desired, have):
    """Keep dotted relationship fields whose root field exists, plus plain fields."""
    out = []
    for f in desired:
        root = f.split(".")[0]
        if (root in have) if "." in f else (f in have):
            out.append(f)
    return out


def sanitize(s, limit=None):
    s = " ".join((s or "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def day_key(rec, field):
    raw = rec.get(field)
    # ActivityDate is a date (no time); CreatedDate is a datetime.
    if raw and "T" not in str(raw):
        return str(raw)[:10]
    d = parse_sf_dt(raw)
    return d.astimezone(dt.timezone.utc).date().isoformat() if d else None


def task_kind(t):
    sub = t.get("TaskSubtype")
    if sub and sub != "Task":
        return {"ListEmail": "Email", "Cadence": "Task"}.get(sub, sub)
    typ = t.get("Type")
    return typ if typ else "Task"


def sparkbar(n, mx, width=24):
    return "█" * round(width * n / mx) if mx else ""


def movers(recent_c, prior_c, top=8):
    rows = []
    for k in set(recent_c) | set(prior_c):
        r, p = recent_c.get(k, 0), prior_c.get(k, 0)
        if r == p:
            continue
        rows.append((k, r, p, r - p))
    rows.sort(key=lambda x: (abs(x[3]), x[1]), reverse=True)
    return rows[:top]


def main():
    ap = argparse.ArgumentParser(description="Day-over-day Salesforce rep-activity monitor.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--days", type=int, default=2,
                    help="Lookback window in days (default 2 = true day-over-day; 7/14 add context).")
    ap.add_argument("--date-field", default="CreatedDate", choices=["CreatedDate", "ActivityDate"],
                    help="Bucket by record creation (default) or by ActivityDate (due/logged date).")
    ap.add_argument("--kinds", default="task,event", help="Which objects: task,event (default both).")
    ap.add_argument("--where", default="", help="Extra SOQL filter ANDed into BOTH queries, "
                    "e.g. \"Owner.UserRole.Name='AE West'\".")
    ap.add_argument("--dark-threshold", type=int, default=1,
                    help="Flag a rep as 'went dark' if prior-day activity >= this and recent = 0 (default 1).")
    ap.add_argument("--drop-pct", type=float, default=40.0,
                    help="Flag the run if team volume fell at/below -this%% day over day (default 40).")
    ap.add_argument("--top-reps", type=int, default=25, help="Max reps in the per-rep table (default 25).")
    ap.add_argument("--subjects", action="store_true",
                    help="Add a per-rep worksheet of recent-day activity subjects (for theming).")
    ap.add_argument("--max-subjects", type=int, default=12, help="Subjects per rep in the worksheet (default 12).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if anyone went dark or volume dropped (alert-only schedulers).")
    args = ap.parse_args()

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    df = args.date_field
    kinds = {k.strip().lower() for k in args.kinds.split(",") if k.strip()}

    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.days)
    base_where = f"{df} >= {sf.soql_lit(cutoff)}"
    if args.where:
        base_where += f" AND ({args.where})"

    records = []  # each tagged with _obj and _kind
    notes = []
    if "task" in kinds:
        have = available_fields(sf, "Task")
        fields = selectable(TASK_FIELDS, have) or ["Id", "OwnerId", "CreatedDate"]
        for t in sf.soql(f"SELECT {', '.join(fields)} FROM Task WHERE {base_where}"):
            t["_obj"] = "Task"
            t["_kind"] = task_kind(t)
            records.append(t)
    if "event" in kinds:
        have = available_fields(sf, "Event")
        fields = selectable(EVENT_FIELDS, have) or ["Id", "OwnerId", "CreatedDate"]
        for e in sf.soql(f"SELECT {', '.join(fields)} FROM Event WHERE {base_where}"):
            e["_obj"] = "Event"
            e["_kind"] = "Meeting"
            records.append(e)

    # Bucket into UTC calendar days.
    by_day = defaultdict(list)
    for r in records:
        k = day_key(r, df)
        if k:
            by_day[k].append(r)
    days = sorted(by_day, reverse=True)
    recent = by_day.get(days[0], []) if days else []
    prior = by_day.get(days[1], []) if len(days) > 1 else []
    rn, pn = len(recent), len(prior)
    delta_pct = ((rn - pn) / pn * 100.0) if pn else (100.0 if rn else 0.0)
    dropped = pn > 0 and delta_pct <= -args.drop_pct

    # Per-rep recent vs prior.
    def by_owner(bucket):
        c = Counter()
        for r in bucket:
            c[soql_get(r, "Owner.Name", "(unknown owner)")] += 1
        return c
    rec_owner, pri_owner = by_owner(recent), by_owner(prior)
    went_dark = sorted(
        [(o, pri_owner[o]) for o in pri_owner
         if pri_owner[o] >= args.dark_threshold and rec_owner.get(o, 0) == 0],
        key=lambda x: x[1], reverse=True)

    needs = len(went_dark) + (1 if dropped else 0)
    arrow = "▲" if rn > pn else ("▼" if rn < pn else "▬")
    now = dt.datetime.now(dt.timezone.utc)

    L = [f"# Salesforce rep-activity day-over-day — {org_label}",
         f"_Window: last {args.days}d by {df} (UTC days) · generated {now:%Y-%m-%d %H:%M UTC} · "
         f"API v{sf.version} · {len(records)} activit(ies) · kinds: {', '.join(sorted(kinds))}_\n"]
    banner = "⚠️  Needs attention" if needs else "✅  All clear"
    L.append(f"**{banner}** — {len(went_dark)} rep(s) went dark"
             + (f", team volume {delta_pct:+.0f}% (drop)" if dropped else "") + ".")
    if days:
        prior_lbl = days[1] if len(days) > 1 else "—"
        L.append(f"**{arrow} {delta_pct:+.0f}%** day over day — {rn} activit(ies) on {days[0]} "
                 f"vs {pn} on {prior_lbl}.")
    else:
        L.append("**No activity in window.**")
    for n in notes:
        L.append(f"- _{n}_")
    L.append("")

    # 1. Per-day volume sparkline.
    if days:
        mx = max(len(by_day[d]) for d in days)
        L.append("## Volume by day\n")
        L.append("| Day (UTC) | Activities | |")
        L.append("|---|---:|---|")
        for d in days:
            n = len(by_day[d])
            L.append(f"| {d} | {n} | {sparkbar(n, mx)} |")
        L.append("")

    # 2. Went dark (lead with the risk).
    if went_dark:
        L.append("## ⚠️ Went dark (had activity, now zero)\n")
        L.append("| Rep | Prior | Recent |")
        L.append("|---|---:|---:|")
        for o, p in went_dark:
            L.append(f"| {sanitize(o)} | {p} | 0 |")
        L.append("")

    # 3. Per-rep movement.
    if rec_owner or pri_owner:
        L.append("## Per-rep movement (recent vs prior)\n")
        L.append("| Rep | Recent | Prior | Δ |")
        L.append("|---|---:|---:|---:|")
        rows = []
        for o in set(rec_owner) | set(pri_owner):
            r, p = rec_owner.get(o, 0), pri_owner.get(o, 0)
            rows.append((o, r, p, r - p))
        rows.sort(key=lambda x: (x[3], -x[1]))  # biggest drops first
        for o, r, p, d in rows[: args.top_reps]:
            flag = " ⚠️" if (p >= args.dark_threshold and r == 0) else ""
            L.append(f"| {sanitize(o)}{flag} | {r} | {p} | {d:+d} |")
        if len(rows) > args.top_reps:
            L.append(f"\n_+{len(rows) - args.top_reps} more rep(s) (raise --top-reps)._")
        L.append("")

    # 4. Activity-kind movers.
    if recent or prior:
        def by_kind(bucket):
            c = Counter()
            for r in bucket:
                c[r.get("_kind") or "Task"] += 1
            return c
        mv = movers(by_kind(recent), by_kind(prior))
        L.append("## Activity-kind movers (day-over-day)\n")
        if mv:
            L.append("| Kind | Recent | Prior | Δ |")
            L.append("|---|---:|---:|---:|")
            for k, r, p, d in mv:
                L.append(f"| {sanitize(str(k))} | {r} | {p} | {d:+d} |")
        else:
            L.append("_No day-over-day change in activity mix._")
        L.append("")

    # 5. Optional subject worksheet.
    if args.subjects and recent:
        L.append("## Recent-day activity subjects (for theming)")
        L.append("_Read the subjects per rep and summarize what the team is actually working on — "
                 "recurring accounts, deal pushes, follow-ups, prospecting bursts._\n")
        per = defaultdict(list)
        for r in recent:
            per[soql_get(r, "Owner.Name", "(unknown owner)")].append(r)
        for o in sorted(per, key=lambda x: len(per[x]), reverse=True):
            items = per[o][: args.max_subjects]
            L.append(f"**{sanitize(o)}** ({len(per[o])})")
            for r in items:
                subj = sanitize(r.get("Subject") or "(no subject)", 120)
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
            f"<title>Rep activity — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and needs:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
