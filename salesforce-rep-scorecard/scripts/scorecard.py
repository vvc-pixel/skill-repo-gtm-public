#!/usr/bin/env python3
"""Salesforce rep scorecard — a manager's per-rep view, this period vs last.

One row per rep (Opportunity owner) over the last --days, compared with the
prior equal-length period:

  * Activities logged   — Tasks + Events created by the rep.
  * Pipeline created    — opps created (count + amount).
  * Closed-won          — count + amount; avg deal size on won.
  * Win rate            — won / (won + lost) for opps closed in the period.
  * Avg sales cycle     — CreatedDate → CloseDate on closed-won.
  * Stale open opps     — open opps with no activity in --stale-days (now).

Then flags reps materially below the team median (value < (1 - --below-pct%) ×
median) on the core metrics, under a Needs-attention / All-clear banner that
leads with anyone who logged zero activity in the window.

Read-only (SOQL SELECTs). Standard library only. Auth via the `sf` CLI or
SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/scorecard.py --target-org snap-prod
  python3 scripts/scorecard.py --days 90 --role "AE West"
  python3 scripts/scorecard.py --owner "Dana Lee" --days 14
"""

import argparse
import datetime as dt
import statistics
from collections import defaultdict

from sf_common import SF, parse_sf_dt

CHUNK = 200  # ids per IN (...) clause
# (key, label, higher_is_better) metrics compared against the team median.
MEDIAN_METRICS = [("acts", "Activities", True),
                  ("created_amt", "Pipeline created", True),
                  ("won_amt", "Closed-won amount", True),
                  ("win_rate", "Win rate", True)]


def money(v):
    return f"{v:,.0f}" if isinstance(v, (int, float)) else "—"


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def soql_str(v):
    return str(v).replace("\\", "\\\\").replace("'", "\\'")


def in_list(ids):
    return ", ".join(f"'{soql_str(x)}'" for x in ids)


def to_date(s):
    try:
        return dt.date.fromisoformat(str(s)[:10]) if s else None
    except ValueError:
        return None


def agg_by_owner(sf, sobject, start, end):
    """{OwnerId: count} of records created in [start, end) via a GROUP BY query."""
    rows = sf.soql(f"SELECT OwnerId, COUNT(Id) n FROM {sobject} "
                   f"WHERE CreatedDate >= {sf.soql_lit(start)} AND CreatedDate < {sf.soql_lit(end)} "
                   f"GROUP BY OwnerId")
    return {r["OwnerId"]: r.get("n") or r.get("expr0") or 0 for r in rows}


def fmt_delta(cur, prev, money_fmt=False):
    if cur is None:
        return "—"
    base = money(cur) if money_fmt else f"{cur:,.0f}"
    if prev is None:
        return base
    d = cur - prev
    return f"{base} ({'+' if d >= 0 else '-'}{money(abs(d)) if money_fmt else f'{abs(d):,.0f}'})"


def fmt_rate(cur, prev):
    if cur is None:
        return "—"
    s = f"{cur * 100:.0f}%"
    return s + (f" ({(cur - prev) * 100:+.0f}pp)" if prev is not None else "")


def main():
    ap = argparse.ArgumentParser(description="Salesforce per-rep scorecard (this period vs prior).")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--days", type=int, default=30,
                    help="Period length in days; compared to the prior equal period (default 30).")
    ap.add_argument("--role", help="Only reps whose UserRole.Name contains this (e.g. 'AE West').")
    ap.add_argument("--owner", help="Only this rep: User Id (005…) or a name fragment.")
    ap.add_argument("--min-opps", type=int, default=3,
                    help="Reps owning fewer opps (open + closed/created in period) are listed but "
                         "excluded from the median and below-median flags (default 3).")
    ap.add_argument("--below-pct", type=float, default=50.0,
                    help="Flag a metric when a rep is this %% or more below the team median (default 50).")
    ap.add_argument("--stale-days", type=int, default=30,
                    help="Open opp with no activity in this many days counts as stale (default 30).")
    ap.add_argument("--where", default="", help="Extra SOQL filter ANDed into the Opportunity queries.")
    ap.add_argument("--list-rows", type=int, default=50, help="Max reps in the scorecard table (default 50).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if any rep logged zero activity in the period.")
    args = ap.parse_args()

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date()
    cur0 = now - dt.timedelta(days=args.days)
    pri0 = now - dt.timedelta(days=2 * args.days)
    cur0_d, pri0_d = cur0.date(), pri0.date()
    notes = []
    extra = f" AND ({args.where})" if args.where else ""

    # 1. Opportunities: created in either period, closed in either period, open now.
    created = sf.soql(f"SELECT Id, OwnerId, Amount, CreatedDate FROM Opportunity "
                      f"WHERE CreatedDate >= {sf.soql_lit(pri0)}{extra}")
    closed = sf.soql(f"SELECT Id, OwnerId, Amount, IsWon, CreatedDate, CloseDate FROM Opportunity "
                     f"WHERE IsClosed = true AND CloseDate >= {pri0_d.isoformat()} "
                     f"AND CloseDate <= {today.isoformat()}{extra}")
    open_opps = sf.soql(f"SELECT Id, OwnerId, Amount, LastActivityDate FROM Opportunity "
                        f"WHERE IsClosed = false{extra}")

    # 2. Rep universe = opportunity owners, resolved to active Users (+ role/owner filter).
    owner_ids = {o["OwnerId"] for o in created + closed + open_opps if o.get("OwnerId")}
    users = {}
    for i in range(0, len(owner_ids), CHUNK):
        ch = list(owner_ids)[i:i + CHUNK]
        try:
            for u in sf.soql(f"SELECT Id, Name, IsActive, UserRole.Name FROM User WHERE Id IN ({in_list(ch)})"):
                users[u["Id"]] = u
        except Exception as e:
            notes.append(f"User lookup failed ({str(e).splitlines()[0]}) — showing raw owner ids, "
                         "no role filter.")
            users = {oid: {"Id": oid, "Name": oid, "IsActive": True} for oid in owner_ids}
            break
    reps = {}
    for uid, u in users.items():
        if not u.get("IsActive", True):
            continue
        role = (u.get("UserRole") or {}).get("Name") or ""
        if args.role and args.role.lower() not in role.lower():
            continue
        if args.owner:
            if args.owner.startswith("005") and len(args.owner) in (15, 18):
                if not uid.startswith(args.owner[:15]):
                    continue
            elif args.owner.lower() not in (u.get("Name") or "").lower():
                continue
        reps[uid] = {"name": u.get("Name") or uid, "role": role}
    inactive = sum(1 for u in users.values() if not u.get("IsActive", True))
    if inactive:
        notes.append(f"{inactive} inactive opportunity owner(s) excluded.")

    # 3. Activities (Tasks + Events) per owner, per period.
    acts = {"cur": defaultdict(int), "pri": defaultdict(int)}
    act_ok = False
    for sobj in ("Task", "Event"):
        try:
            for per, (a, b) in (("cur", (cur0, now)), ("pri", (pri0, cur0))):
                for oid, n in agg_by_owner(sf, sobj, a, b).items():
                    acts[per][oid] += n
            act_ok = True
        except Exception as e:
            notes.append(f"{sobj} query failed ({str(e).splitlines()[0]}) — excluded from activity counts.")
    if not act_ok:
        notes.append("No activity data available — zero-activity check disabled.")

    # 4. Per-rep metrics for each period.
    def blank():
        return {"acts": 0, "created_n": 0, "created_amt": 0.0, "won_n": 0, "won_amt": 0.0,
                "lost_n": 0, "cycles": []}
    m = {uid: {"cur": blank(), "pri": blank(), "open": 0, "stale": 0, "touched": set()} for uid in reps}
    for uid in reps:
        m[uid]["cur"]["acts"] = acts["cur"].get(uid, 0)
        m[uid]["pri"]["acts"] = acts["pri"].get(uid, 0)
    for o in created:
        uid = o.get("OwnerId")
        if uid not in m:
            continue
        cd = parse_sf_dt(o.get("CreatedDate"))
        per = "cur" if cd and cd >= cur0 else "pri"
        m[uid][per]["created_n"] += 1
        m[uid][per]["created_amt"] += o.get("Amount") or 0
        if per == "cur":
            m[uid]["touched"].add(o["Id"])
    for o in closed:
        uid = o.get("OwnerId")
        if uid not in m:
            continue
        cl = to_date(o.get("CloseDate"))
        per = "cur" if cl and cl >= cur0_d else "pri"
        b = m[uid][per]
        if per == "cur":
            m[uid]["touched"].add(o["Id"])
        if o.get("IsWon"):
            b["won_n"] += 1
            b["won_amt"] += o.get("Amount") or 0
            cr = parse_sf_dt(o.get("CreatedDate"))
            if cr and cl:
                b["cycles"].append(max((cl - cr.date()).days, 0))
        else:
            b["lost_n"] += 1
    for o in open_opps:
        uid = o.get("OwnerId")
        if uid not in m:
            continue
        m[uid]["open"] += 1
        m[uid]["touched"].add(o["Id"])
        la = to_date(o.get("LastActivityDate"))
        if la is None or (today - la).days >= args.stale_days:
            m[uid]["stale"] += 1
    for uid, r in m.items():
        for per in ("cur", "pri"):
            b = r[per]
            dec = b["won_n"] + b["lost_n"]
            b["win_rate"] = b["won_n"] / dec if dec else None
            b["cycle"] = sum(b["cycles"]) / len(b["cycles"]) if b["cycles"] else None
            b["avg_deal"] = b["won_amt"] / b["won_n"] if b["won_n"] else None

    # 5. Team medians (over reps meeting --min-opps) and below-median flags.
    scored = [uid for uid in m if len(m[uid]["touched"]) >= args.min_opps]
    low_vol = [uid for uid in m if uid not in scored]
    medians = {}
    for key, _lbl, _hib in MEDIAN_METRICS:
        vals = [m[u]["cur"][key] for u in scored if m[u]["cur"][key] is not None]
        medians[key] = statistics.median(vals) if vals else None
    factor = 1 - args.below_pct / 100.0
    flags = defaultdict(list)
    for uid in scored:
        for key, lbl, _hib in MEDIAN_METRICS:
            v, med = m[uid]["cur"][key], medians[key]
            if med and v is not None and v < factor * med:
                shown = (f"{v * 100:.0f}% vs {med * 100:.0f}%" if key == "win_rate"
                         else f"{money(v)} vs {money(med)}")
                flags[uid].append(f"{lbl} {shown}")
    zero_act = sorted([uid for uid in m if act_ok and m[uid]["cur"]["acts"] == 0],
                      key=lambda u: reps[u]["name"])

    # Team totals.
    def tot(per, key):
        return sum(m[u][per][key] for u in m)
    t_won = {p: (tot(p, "won_n"), tot(p, "lost_n")) for p in ("cur", "pri")}
    t_wr = {p: (w / (w + l) if (w + l) else None) for p, (w, l) in t_won.items()}

    L = [f"# Salesforce rep scorecard — {org_label}",
         f"_Last {args.days}d ({cur0_d} → {today}) vs prior {args.days}d ({pri0_d} → {cur0_d}) · "
         f"generated {now:%Y-%m-%d %H:%M UTC} · API v{sf.version} · {len(reps)} rep(s)"
         + (f" · role ~ {args.role}" if args.role else "")
         + (f" · owner ~ {args.owner}" if args.owner else "") + "_\n"]
    needs = bool(zero_act) or bool(flags)
    banner = "⚠️  Needs attention" if needs else "✅  All clear"
    L.append(f"**{banner}** — {len(zero_act)} rep(s) with zero activity, "
             f"{len(flags)} rep(s) materially below team median (≥{args.below_pct:.0f}% under).")
    L.append(f"\nTeam: activities {fmt_delta(tot('cur', 'acts'), tot('pri', 'acts'))} · "
             f"pipeline created {fmt_delta(tot('cur', 'created_amt'), tot('pri', 'created_amt'), True)} "
             f"({tot('cur', 'created_n')} opps) · won {fmt_delta(tot('cur', 'won_amt'), tot('pri', 'won_amt'), True)} "
             f"({t_won['cur'][0]} deals) · win rate {fmt_rate(t_wr['cur'], t_wr['pri'])}.")
    for n in notes:
        L.append(f"- _{n}_")
    L.append("")

    if not reps:
        L.append("_No reps in scope (no active opportunity owners match the filters)._")

    if zero_act:
        L.append(f"## ⚠️ Zero activity in the last {args.days}d\n")
        L.append("| Rep | Role | Prior-period activities | Open opps | Stale open |")
        L.append("|---|---|---:|---:|---:|")
        for uid in zero_act:
            r = m[uid]
            L.append(f"| {sanitize(reps[uid]['name'])} | {sanitize(reps[uid]['role'] or '—')} | "
                     f"{r['pri']['acts']} | {r['open']} | {r['stale']} |")
        L.append("")

    if flags:
        L.append("## ⚠️ Materially below team median\n")
        L.append("| Rep | Below median on (rep vs median) |")
        L.append("|---|---|")
        for uid in sorted(flags, key=lambda u: -len(flags[u])):
            L.append(f"| {sanitize(reps[uid]['name'])} | {sanitize('; '.join(flags[uid]))} |")
        L.append("")

    if reps:
        L.append("## Scorecard (current period, Δ vs prior)\n")
        L.append("| Rep | Activities | Pipe created # | Pipe created amt | Won # | Won amt | Win rate "
                 "| Avg cycle (d) | Avg deal | Open | Stale | |")
        L.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
        order = sorted(scored, key=lambda u: (-len(flags.get(u, [])), -m[u]["cur"]["won_amt"])) + \
            sorted(low_vol, key=lambda u: reps[u]["name"])
        for uid in order[: args.list_rows]:
            c, p, r = m[uid]["cur"], m[uid]["pri"], m[uid]
            mark = ("⚠️" if (uid in flags or uid in zero_act) else "") + (" (low vol)" if uid in low_vol else "")
            L.append(f"| {sanitize(reps[uid]['name'], 30)} | {fmt_delta(c['acts'], p['acts'])} | "
                     f"{fmt_delta(c['created_n'], p['created_n'])} | "
                     f"{fmt_delta(c['created_amt'], p['created_amt'], True)} | "
                     f"{fmt_delta(c['won_n'], p['won_n'])} | {fmt_delta(c['won_amt'], p['won_amt'], True)} | "
                     f"{fmt_rate(c['win_rate'], p['win_rate'])} | "
                     f"{fmt_delta(c['cycle'], p['cycle'])} | {money(c['avg_deal'])} | {r['open']} | "
                     f"{r['stale']} | {mark} |")
        if len(order) > args.list_rows:
            L.append(f"\n_+{len(order) - args.list_rows} more rep(s) (raise --list-rows)._")
        L.append("")
        L.append("**Team medians** (reps with ≥ " + str(args.min_opps) + " opps): "
                 + " · ".join(f"{lbl} " + ("—" if medians[k] is None else
                                           (f"{medians[k] * 100:.0f}%" if k == "win_rate" else money(medians[k])))
                              for k, lbl, _ in MEDIAN_METRICS)
                 + (f"\n\n_{len(low_vol)} low-volume rep(s) (< {args.min_opps} opps) listed but not "
                    "benchmarked._" if low_vol else ""))
        L.append("")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Rep scorecard — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and zero_act:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
