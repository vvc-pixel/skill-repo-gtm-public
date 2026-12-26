#!/usr/bin/env python3
"""Gong conversation insights from the Gong-for-Salesforce managed package.

Gong syncs call/conversation records into Salesforce as managed-package objects
(namespace `Gong__`, e.g. `Gong__Gong_Call__c`). The exact object and field API
names drift across package versions, so this skill **discovers** them at runtime
instead of hardcoding:

  1. Lists SObjects in the Gong namespace and finds the call/conversation object
     (override with --call-object).
  2. Describes it and heuristically maps the fields that matter — title, call
     time, duration, owner, and whether the call is tied to an Account/Opportunity.
  3. Buckets calls into UTC days and reports volume day-over-day, who's getting
     customer time (per-rep call count + talk time), opportunity linkage, the
     longest calls, and a worksheet of call titles for theming.

You (Claude) then read the title worksheet and theme what customers are actually
talking about. If the package isn't found, the script prints which managed-package
namespaces *are* present so you can re-run with the right --namespace.

Read-only (describe + SOQL SELECTs). Standard library only. Auth via the `sf` CLI
or SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/gong.py --target-org snap-prod
  python3 scripts/gong.py --days 7
  python3 scripts/gong.py --call-object Gong__Gong_Call__c   # skip discovery
  python3 scripts/gong.py --list-objects                     # just show Gong objects
"""

import argparse
import datetime as dt
from collections import Counter, defaultdict

from sf_common import SF, parse_sf_dt, soql_get


def list_sobjects(sf):
    d = sf.get_json(f"/services/data/v{sf.version}/sobjects/")
    return d.get("sobjects", [])


def namespace_of(name):
    # Managed custom objects look like Namespace__Object__c.
    return name.split("__")[0] if ("__" in name and name.endswith("__c")) else None


def describe(sf, sobject):
    return sf.get_json(f"/services/data/v{sf.version}/sobjects/{sobject}/describe")


def _kw(field, words):
    blob = (field["name"] + " " + (field.get("label") or "")).lower()
    return any(w in blob for w in words)


def pick_field(fields, types, words, exclude=()):
    """Best field matching a SOQL type and any keyword, by keyword priority order."""
    cand = [f for f in fields if f["type"] in types and not _kw(f, exclude)]
    for w in words:  # priority: earlier keywords win
        for f in cand:
            if w in (f["name"] + " " + (f.get("label") or "")).lower():
                return f["name"]
    return None


def map_fields(desc):
    fields = desc.get("fields", [])
    names = {f["name"] for f in fields}
    title = pick_field(fields, {"string", "textarea"}, ["title", "subject", "name"]) \
        or ("Name" if "Name" in names else None)
    when = pick_field(fields, {"datetime"}, ["start", "scheduled", "occurred", "call", "date"]) \
        or pick_field(fields, {"date"}, ["start", "scheduled", "occurred", "call", "date"])
    when_type = next((f["type"] for f in fields if f["name"] == when), None) if when else None
    # Gong also stores time spent on one topic ("Pricing Duration"): not the call's length.
    dur = pick_field(fields, {"double", "int", "currency"}, ["duration", "length", "talk"],
                     exclude=("pricing", "topic"))
    dur_unit = "min" if any(f["name"] == dur and _kw(f, ["min"]) for f in fields) else "sec"
    direction = pick_field(fields, {"string", "picklist"}, ["direction"])
    account = pick_field(fields, {"reference"}, ["account"])
    opp = pick_field(fields, {"reference"}, ["opportunit"])
    owner = "OwnerId" if "OwnerId" in names else None
    return {"title": title, "when": when, "when_type": when_type, "dur": dur,
            "dur_unit": dur_unit, "direction": direction, "account": account,
            "opp": opp, "owner": owner}


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def day_key(raw):
    if not raw:
        return None
    if "T" not in str(raw):
        return str(raw)[:10]
    d = parse_sf_dt(raw)
    return d.astimezone(dt.timezone.utc).date().isoformat() if d else None


def sparkbar(n, mx, width=24):
    return "█" * round(width * n / mx) if mx else ""


def fmt_minutes(total_min):
    h, m = divmod(int(round(total_min)), 60)
    return f"{h}:{m:02d}" if h else f"{m}m"


def main():
    ap = argparse.ArgumentParser(description="Gong conversation insights from the Salesforce managed package.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--namespace", default="Gong", help="Managed-package namespace prefix (default Gong).")
    ap.add_argument("--call-object", help="Skip discovery; use this object API name (e.g. Gong__Gong_Call__c).")
    ap.add_argument("--list-objects", action="store_true", help="Just list the namespace's objects and exit.")
    ap.add_argument("--days", type=int, default=2,
                    help="Lookback window in days (default 2 = true day-over-day; 7/14 add context).")
    ap.add_argument("--top-reps", type=int, default=25, help="Max reps in the per-rep table (default 25).")
    ap.add_argument("--max-titles", type=int, default=60, help="Call titles in the worksheet per day (default 60).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    args = ap.parse_args()

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    ns = args.namespace.rstrip("_")

    # --- discover the namespace's objects --------------------------------- #
    objs = list_sobjects(sf)
    gong_objs = sorted((o for o in objs if o.get("name", "").startswith(ns + "__")),
                       key=lambda o: o["name"])

    if not gong_objs:
        present = Counter(namespace_of(o.get("name", "")) for o in objs)
        present.pop(None, None)
        top = ", ".join(f"{k} ({v})" for k, v in present.most_common(15)) or "none found"
        print(f"# Gong conversation insights — {org_label}\n\n"
              f"_No SObjects in the `{ns}__` namespace on this org._\n\n"
              f"**Managed-package namespaces present:** {top}\n\n"
              f"If Gong is installed under a different prefix, re-run with `--namespace <prefix>`.")
        raise SystemExit(0)

    if args.list_objects:
        print(f"# Gong namespace objects — {org_label}\n\n"
              f"_{len(gong_objs)} object(s) in `{ns}__` · API v{sf.version}_\n")
        for o in gong_objs:
            q = "" if o.get("queryable", True) else " (not queryable)"
            print(f"- `{o['name']}` — {o.get('label','')}{q}")
        raise SystemExit(0)

    # --- find the call/conversation object -------------------------------- #
    if args.call_object:
        call_obj = args.call_object
    else:
        # Prefer an object whose name says "call" or "conversation" but isn't a
        # child like participant/snippet/comment/topic/action.
        BAD = ("participant", "snippet", "comment", "topic", "action", "tracker",
               "highlight", "user", "team", "scorecard", "question")
        cands = [o["name"] for o in gong_objs
                 if any(w in o["name"].lower() for w in ("call", "conversation"))
                 and not any(b in o["name"].lower() for b in BAD)]
        call_obj = cands[0] if cands else gong_objs[0]["name"]

    desc = describe(sf, call_obj)
    if not desc.get("queryable", True):
        raise SystemExit(f"ERROR: {call_obj} is not queryable for this user.")
    fm = map_fields(desc)

    # --- build and run the query ------------------------------------------ #
    when = fm["when"] or "CreatedDate"
    when_type = fm["when_type"] or "datetime"
    # From midnight, so the oldest day is whole and a fair comparison.
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.days)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    lit = (cutoff.strftime("%Y-%m-%d") if when_type == "date" else sf.soql_lit(cutoff))

    sel = ["Id"]
    for f in (fm["title"], when, fm["dur"], fm["direction"], fm["account"], fm["opp"]):
        if f and f not in sel:
            sel.append(f)
    if fm["owner"]:
        sel += ["OwnerId", "Owner.Name"]

    calls = sf.soql(f"SELECT {', '.join(sel)} FROM {call_obj} "
                    f"WHERE {when} >= {lit} ORDER BY {when} DESC")

    # Bucket into UTC days.
    by_day = defaultdict(list)
    for c in calls:
        k = day_key(c.get(when))
        if k:
            by_day[k].append(c)
    days = sorted(by_day, reverse=True)
    recent = by_day.get(days[0], []) if days else []
    prior = by_day.get(days[1], []) if len(days) > 1 else []
    rn, pn = len(recent), len(prior)
    arrow = "▲" if rn > pn else ("▼" if rn < pn else "▬")
    now = dt.datetime.now(dt.timezone.utc)

    def minutes(c):
        v = c.get(fm["dur"]) if fm["dur"] else None
        if not isinstance(v, (int, float)):
            return 0.0
        return v / 60.0 if fm["dur_unit"] == "sec" else float(v)

    L = [f"# Gong conversation insights — {org_label}",
         f"_Window: last {args.days}d · generated {now:%Y-%m-%d %H:%M UTC} · API v{sf.version}_\n"]
    L.append(f"_Call object: `{call_obj}` · {len(calls)} call(s) · "
             f"date field `{when}`, title `{fm['title'] or '—'}`, "
             f"duration `{fm['dur'] or '—'}` ({fm['dur_unit']})_")
    if pn:
        L.append(f"\n**{arrow} {(rn - pn) / pn * 100.0:+.0f}%** day over day — {rn} call(s) on {days[0]} "
                 f"vs {pn} on {days[1]}.")
    elif days:
        L.append(f"\n**{rn} call(s) on {days[0]}**, no earlier day with calls in the window to compare.")
    else:
        L.append("\n**No calls in window.**")
    L.append("")

    # 1. Volume by day.
    if days:
        mx = max(len(by_day[d]) for d in days)
        L.append("## Calls by day\n")
        L.append("| Day (UTC) | Calls | Talk time | |")
        L.append("|---|---:|---:|---|")
        for d in days:
            n = len(by_day[d])
            tt = fmt_minutes(sum(minutes(c) for c in by_day[d])) if fm["dur"] else "—"
            L.append(f"| {d} | {n} | {tt} | {sparkbar(n, mx)} |")
        L.append("")

    # 2. Who's getting customer time (per-rep, recent day).
    if fm["owner"] and recent:
        per = defaultdict(lambda: [0, 0.0])
        for c in recent:
            o = soql_get(c, "Owner.Name", "(unknown)")
            per[o][0] += 1
            per[o][1] += minutes(c)
        rows = sorted(per.items(), key=lambda kv: kv[1][1], reverse=True)
        L.append("## Who's on calls (recent day)\n")
        L.append("| Rep | Calls | Talk time |")
        L.append("|---|---:|---:|")
        for o, (n, mins) in rows[: args.top_reps]:
            L.append(f"| {sanitize(o)} | {n} | {fmt_minutes(mins) if fm['dur'] else '—'} |")
        if len(rows) > args.top_reps:
            L.append(f"\n_+{len(rows) - args.top_reps} more rep(s)._")
        L.append("")

    # 3. Opportunity linkage + longest calls.
    if recent:
        if fm["opp"]:
            tied = sum(1 for c in recent if c.get(fm["opp"]))
            pct = tied / rn * 100.0 if rn else 0.0
            L.append(f"## Pipeline linkage\n\n_{tied}/{rn} recent-day call(s) "
                     f"({pct:.0f}%) are tied to an Opportunity._\n")
        if fm["dur"]:
            longest = sorted(recent, key=minutes, reverse=True)[:5]
            if longest and minutes(longest[0]) > 0:
                L.append("## Longest calls (recent day)\n")
                L.append("| Length | Title | Rep |")
                L.append("|---:|---|---|")
                for c in longest:
                    title = sanitize(c.get(fm["title"]) if fm["title"] else "(untitled)", 80)
                    rep = sanitize(soql_get(c, "Owner.Name", "—")) if fm["owner"] else "—"
                    L.append(f"| {fmt_minutes(minutes(c))} | {title} | {rep} |")
                L.append("")

    # 4. Title worksheet for theming.
    if fm["title"] and (recent or prior):
        L.append("## Call titles for theming")
        L.append("_Read the call titles below and group them into the themes customers are "
                 "actually talking about — pricing, onboarding, renewals, competitors, "
                 "specific products. Call out what's new or rising vs the prior day._\n")
        for label, day, bucket in (("Recent", days[0] if days else None, recent),
                                    ("Prior", days[1] if len(days) > 1 else None, prior)):
            if not bucket:
                continue
            shown = bucket[: args.max_titles]
            L.append(f"### {label} day — {day} ({len(bucket)} call(s)"
                     + (f", showing {len(shown)}" if len(bucket) > len(shown) else "") + ")\n")
            for c in shown:
                title = sanitize(c.get(fm["title"]) or "(untitled)", 120)
                rep = f" — {sanitize(soql_get(c, 'Owner.Name', ''))}" if fm["owner"] else ""
                L.append(f"- {title}{rep}")
            L.append("")

    # 5. Other Gong objects available (orientation).
    others = [o for o in gong_objs if o["name"] != call_obj]
    if others:
        L.append("## Other Gong objects available\n")
        L.append("_Discovered in the namespace — drill into these for trackers, participants, etc._\n")
        for o in others[:30]:
            L.append(f"- `{o['name']}` — {o.get('label','')}")
        L.append("")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Gong insights — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}a{color:#58a6ff;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")


if __name__ == "__main__":
    main()
