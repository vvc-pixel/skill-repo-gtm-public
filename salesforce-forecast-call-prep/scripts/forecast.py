#!/usr/bin/env python3
"""Salesforce forecast-call prep — what do I say on Monday's forecast call?

Week-over-week view of the period's forecast, rebuilt from OpportunityHistory:

  * Totals       — Closed / Commit / Best Case / Pipeline (ForecastCategoryName)
                   for opps closing in the period, now vs N days ago, with deltas.
  * Commit moves — what moved INTO Commit (new, upgraded, pulled in) and what
                   moved OUT (won, lost, downgraded, slipped) since N days ago.
  * Slipped      — deals that were in the period N days ago and aren't now.
  * New / moved in — deals created into the period, or moved in from another one.
  * Won / lost   — deals in the period that closed since N days ago.
  * Biggest changes — largest amount / category swings on deals still in period.
  * Per-owner rollup — category totals, WoW change in Closed+Commit, and (with
                   --quota CSV) attainment and gap to quota.

The "N days ago" state of each opp is the last OpportunityHistory row at or
before that moment; opps with no history since then are unchanged. You (Claude)
turn the tables into talking points: the number, what changed and why, the
risks to call out, and the asks.

Read-only (SOQL SELECTs). Standard library only. Auth via the `sf` CLI or
SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/forecast.py --target-org snap-prod
  python3 scripts/forecast.py --period fiscal --quota quotas.csv
  python3 scripts/forecast.py --period 2026-Q4 --days 14 --owner "Dana Reyes"
"""

import argparse
import csv
import datetime as dt
import re
from collections import defaultdict

from sf_common import SF, parse_sf_dt, soql_get

OPP_FIELDS = ["Id", "Name", "StageName", "Amount", "CloseDate", "ForecastCategoryName",
              "IsClosed", "IsWon", "CreatedDate", "OwnerId", "Owner.Name", "Account.Name"]
# OpportunityHistory.ForecastCategory stores the API value; map to the display names
# ForecastCategoryName uses on the live record.
FC_MAP = {"Forecast": "Commit", "BestCase": "Best Case", "Pipeline": "Pipeline",
          "Closed": "Closed", "Omitted": "Omitted"}
CATS = ["Closed", "Commit", "Best Case", "Pipeline", "Omitted"]
CHUNK = 150


def money(v):
    return f"{v:,.0f}"


def signed(v):
    return f"{'+' if v > 0 else ''}{v:,.0f}"


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def soql_str(s):
    return s.replace("\\", "\\\\").replace("'", "\\'")


def short_err(e):
    return sanitize(str(e).splitlines()[0], 120)


def owner_clause(owner):
    if re.fullmatch(r"005[A-Za-z0-9]{12}([A-Za-z0-9]{3})?", owner):
        return f"OwnerId = '{owner}'"
    return f"Owner.Name LIKE '%{soql_str(owner)}%'"


def query_in(sf, template, ids):
    out = []
    ids = list(ids)
    for i in range(0, len(ids), CHUNK):
        lit = ", ".join(f"'{x}'" for x in ids[i: i + CHUNK])
        out.extend(sf.soql(template.format(ids=lit)))
    return out


def quarter_bounds(year, q):
    start = dt.date(year, 3 * (q - 1) + 1, 1)
    end = dt.date(year + (q == 4), (3 * q) % 12 + 1, 1)
    return start, end


def resolve_period(sf, spec, today, notes):
    """→ (start_date, end_date_exclusive, label)."""
    spec = (spec or "quarter").strip().lower()
    cq = (today.month - 1) // 3 + 1
    if spec == "fiscal":
        try:
            rows = sf.soql("SELECT StartDate, EndDate, FullyQualifiedLabel FROM Period "
                           "WHERE Type = 'Quarter' AND StartDate <= TODAY AND EndDate >= TODAY")
            if rows:
                r = rows[0]
                end = dt.date.fromisoformat(r["EndDate"]) + dt.timedelta(days=1)
                return dt.date.fromisoformat(r["StartDate"]), end, \
                    r.get("FullyQualifiedLabel") or f"fiscal quarter {r['StartDate']}"
            notes.append("No fiscal Period row covers today — using the calendar quarter.")
        except Exception as e:
            notes.append(f"Period object not queryable ({short_err(e)}) — using the calendar quarter.")
        spec = "quarter"
    if spec in ("quarter", "this-quarter"):
        s, e = quarter_bounds(today.year, cq)
        return s, e, f"{today.year}-Q{cq}"
    if spec == "next-quarter":
        y, q = (today.year + 1, 1) if cq == 4 else (today.year, cq + 1)
        s, e = quarter_bounds(y, q)
        return s, e, f"{y}-Q{q}"
    m = re.fullmatch(r"(\d{4})-?q([1-4])", spec)
    if m:
        s, e = quarter_bounds(int(m.group(1)), int(m.group(2)))
        return s, e, f"{m.group(1)}-Q{m.group(2)}"
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2}):(\d{4}-\d{2}-\d{2})", spec)
    if m:
        s, e = dt.date.fromisoformat(m.group(1)), dt.date.fromisoformat(m.group(2))
        return s, e + dt.timedelta(days=1), "custom range"
    raise SystemExit(f"ERROR: unrecognized --period {spec!r} "
                     "(use quarter, next-quarter, fiscal, 2026-Q4, or 2026-10-01:2026-12-31).")


def load_quota(path):
    """CSV of owner,quota (owner = User Id or full name; header row optional)."""
    q = {}
    with open(path, newline="") as f:
        for row in csv.reader(f):
            if len(row) < 2:
                continue
            val = re.sub(r"[,$\s]", "", row[1])
            try:
                q[row[0].strip().lower()] = float(val)
            except ValueError:
                continue  # header or junk row
    return q


def in_period(close, start, end):
    return bool(close) and start.isoformat() <= close[:10] < end.isoformat()


def main():
    ap = argparse.ArgumentParser(description="Salesforce forecast-call prep: week-over-week forecast movement.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--period", default="quarter",
                    help="quarter (default, calendar), next-quarter, fiscal (Period object), "
                         "2026-Q4, or START:END dates.")
    ap.add_argument("--days", type=int, default=7, help="Compare against the state this many days ago (default 7).")
    ap.add_argument("--owner", help="Only this owner's deals — a User Id (005…) or a name fragment.")
    ap.add_argument("--where", default="", help="Extra SOQL filter ANDed in, e.g. \"Type='New Business'\".")
    ap.add_argument("--quota", metavar="CSV", help="CSV of owner,quota (owner = User Id or name) for attainment.")
    ap.add_argument("--list-rows", type=int, default=25, help="Rows per detail table (default 25).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if any Commit deal slipped, was lost, or was downgraded.")
    args = ap.parse_args()

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    now = dt.datetime.now(dt.timezone.utc)
    t0 = now - dt.timedelta(days=args.days)
    t0_lit = sf.soql_lit(t0)
    notes = []
    start, end, plabel = resolve_period(sf, args.period, now.date(), notes)

    filt = ""
    if args.owner:
        filt += f" AND {owner_clause(args.owner)}"
    if args.where:
        filt += f" AND ({args.where})"
    sel = ", ".join(OPP_FIELDS)

    # --- current state: everything closing in the period ------------------- #
    cur = {o["Id"]: o for o in sf.soql(
        f"SELECT {sel} FROM Opportunity WHERE CloseDate >= {start.isoformat()} "
        f"AND CloseDate < {end.isoformat()}{filt}")}

    # --- state N days ago from OpportunityHistory -------------------------- #
    then = {}          # opp id -> {"cat","amt","close","stage"} as of t0
    changed = set()
    hist_ok = True
    try:
        changed = {r["OpportunityId"] for r in sf.soql(
            f"SELECT OpportunityId FROM OpportunityHistory WHERE CreatedDate >= {t0_lit}")}
        if changed:
            latest = {}
            for r in query_in(sf, "SELECT OpportunityId, StageName, Amount, CloseDate, ForecastCategory, "
                                  "CreatedDate FROM OpportunityHistory WHERE OpportunityId IN ({ids}) "
                                  f"AND CreatedDate <= {t0_lit}", changed):
                k = r["OpportunityId"]
                if k not in latest or (r.get("CreatedDate") or "") > (latest[k].get("CreatedDate") or ""):
                    latest[k] = r
            for k, r in latest.items():
                fc = r.get("ForecastCategory")
                then[k] = {"cat": FC_MAP.get(fc, fc or "(none)"), "amt": r.get("Amount") or 0,
                           "close": r.get("CloseDate") or "", "stage": r.get("StageName")}
    except Exception as e:
        hist_ok = False
        notes.append(f"OpportunityHistory not queryable ({short_err(e)}) — week-over-week sections skipped.")

    # Opps that were in the period at t0 but aren't now (slipped / pulled earlier).
    gone = [k for k, v in then.items() if k not in cur and in_period(v["close"], start, end)]
    if gone:
        for o in query_in(sf, f"SELECT {sel} FROM Opportunity WHERE Id IN ({{ids}}){filt}", gone):
            cur.setdefault(o["Id"], o)

    def now_state(o):
        return {"cat": o.get("ForecastCategoryName") or "(none)", "amt": o.get("Amount") or 0,
                "close": o.get("CloseDate") or "", "stage": o.get("StageName")}

    deals = []
    unknown = 0
    for k, o in cur.items():
        n = now_state(o)
        created = parse_sf_dt(o.get("CreatedDate"))
        if not hist_ok or k not in changed:
            p = n                                   # untouched since t0
            if created and created > t0:
                p = None                            # (only if history is missing)
        elif k in then:
            p = then[k]
        elif created and created > t0:
            p = None                                # created since t0
        else:
            p = n                                   # history gap; assume unchanged
            unknown += 1
        deals.append({"o": o, "now": n, "then": p,
                      "in_now": in_period(n["close"], start, end),
                      "in_then": bool(p) and in_period(p["close"], start, end)})
    if unknown:
        notes.append(f"{unknown} changed opp(s) had no history row before {t0:%Y-%m-%d}; treated as unchanged.")

    # --- totals now vs then ------------------------------------------------ #
    tot_now, tot_then = defaultdict(float), defaultdict(float)
    cnt_now = defaultdict(int)
    for d in deals:
        if d["in_now"]:
            tot_now[d["now"]["cat"]] += d["now"]["amt"]
            cnt_now[d["now"]["cat"]] += 1
        if d["in_then"]:
            tot_then[d["then"]["cat"]] += d["then"]["amt"]

    # --- movement buckets -------------------------------------------------- #
    commit_in, commit_out, slipped, pulled, new, won, lost, changes = [], [], [], [], [], [], [], []
    for d in deals:
        o, n, p = d["o"], d["now"], d["then"]
        was_c = d["in_then"] and p["cat"] == "Commit"
        is_c = d["in_now"] and n["cat"] == "Commit"
        if is_c and not was_c:
            why = ("new deal" if p is None else
                   f"moved in from {p['close']}" if not d["in_then"] else f"up from {p['cat']}")
            commit_in.append((d, why))
        if was_c and not is_c:
            if d["in_now"] and o.get("IsWon"):
                why = "won ✅"
            elif o.get("IsClosed") and not o.get("IsWon"):
                why = f"lost ({n['stage']})"
            elif not d["in_now"]:
                why = f"slipped to {n['close']}"
            else:
                why = f"down to {n['cat']}"
            commit_out.append((d, why))
        if d["in_then"] and not d["in_now"]:
            slipped.append((d, f"{p['close']} → {n['close']}" + (" (closed)" if o.get("IsClosed") else "")))
        if d["in_now"] and p is not None and not d["in_then"]:
            pulled.append((d, f"{p['close']} → {n['close']}"))
        if d["in_now"] and p is None:
            new.append((d, n["cat"]))
        if d["in_now"] and o.get("IsClosed") and (p is None or p["stage"] != n["stage"]):
            (won if o.get("IsWon") else lost).append((d, n["stage"]))
        if d["in_now"] and d["in_then"]:
            da = n["amt"] - p["amt"]
            if da or n["cat"] != p["cat"]:
                bits = []
                if n["cat"] != p["cat"]:
                    bits.append(f"{p['cat']} → {n['cat']}")
                if da:
                    bits.append(f"amount {money(p['amt'])} → {money(n['amt'])}")
                changes.append((d, "; ".join(bits), da))

    # Bad Commit exits = everything except wins.
    bad_out = [(d, w) for d, w in commit_out if not w.startswith("won")]
    commit_delta = tot_now["Commit"] - tot_then["Commit"]
    fcast_now = tot_now["Closed"] + tot_now["Commit"]
    fcast_then = tot_then["Closed"] + tot_then["Commit"]
    needs = len(bad_out) + len([s for s in slipped if not s[0]["o"].get("IsClosed")])

    # --- report ------------------------------------------------------------ #
    L = [f"# Salesforce forecast-call prep — {org_label}",
         f"_Period {plabel} ({start} → {end - dt.timedelta(days=1)}) · vs {args.days}d ago "
         f"({t0:%Y-%m-%d}) · generated {now:%Y-%m-%d %H:%M UTC} · API v{sf.version} · "
         f"{sum(1 for d in deals if d['in_now'])} opp(s) in period"
         + (f" · owner ~ {sanitize(args.owner)}" if args.owner else "") + "_\n"]
    banner = "⚠️  Needs attention" if needs else "✅  Steady"
    slip_val = sum(d["then"]["amt"] for d, _ in slipped if not d["o"].get("IsClosed"))
    L.append(f"**{banner}** — Closed+Commit **{money(fcast_now)}** ({signed(fcast_now - fcast_then)} WoW) · "
             f"Commit {money(tot_now['Commit'])} ({signed(commit_delta)}) · "
             f"{len(bad_out)} deal(s) left Commit (not won) · "
             f"{len([s for s in slipped if not s[0]['o'].get('IsClosed')])} slipped out of period "
             f"({money(slip_val)}).")
    for n in notes:
        L.append(f"- _{n}_")
    L.append("")

    L.append("## Forecast by category\n")
    L.append(f"| Category | Opps | Now | {args.days}d ago | Δ |")
    L.append("|---|---:|---:|---:|---:|")
    cats = CATS + sorted(c for c in set(tot_now) | set(tot_then) if c not in CATS)
    for c in cats:
        if not (tot_now[c] or tot_then[c] or cnt_now[c]) and c not in ("Closed", "Commit"):
            continue
        L.append(f"| {c} | {cnt_now[c]} | {money(tot_now[c])} | {money(tot_then[c])} | "
                 f"{signed(tot_now[c] - tot_then[c])} |")
    L.append(f"| **Closed + Commit** | | **{money(fcast_now)}** | {money(fcast_then)} | "
             f"**{signed(fcast_now - fcast_then)}** |")
    L.append(f"| Closed + Commit + Best Case | | {money(fcast_now + tot_now['Best Case'])} | "
             f"{money(fcast_then + tot_then['Best Case'])} | "
             f"{signed(fcast_now + tot_now['Best Case'] - fcast_then - tot_then['Best Case'])} |")
    L.append("")

    def table(title, rows, amt_of, hint=None):
        if not rows:
            return
        rows = sorted(rows, key=lambda x: -abs(amt_of(x)))
        L.append(f"## {title} ({len(rows)} · {money(sum(amt_of(x) for x in rows))})\n")
        if hint:
            L.append(f"_{hint}_\n")
        L.append("| Opportunity | Account | Owner | Amount | Stage | Close | What happened |")
        L.append("|---|---|---|---:|---|---|---|")
        for x in rows[: args.list_rows]:
            d, why = x[0], x[1]
            o = d["o"]
            L.append(f"| {sanitize(o.get('Name'), 50)} | {sanitize(soql_get(o, 'Account.Name'), 30)} | "
                     f"{sanitize(soql_get(o, 'Owner.Name'))} | {money(amt_of(x))} | "
                     f"{sanitize(d['now']['stage'])} | {d['now']['close'] or '—'} | {sanitize(why)} |")
        if len(rows) > args.list_rows:
            L.append(f"\n_+{len(rows) - args.list_rows} more (raise --list-rows)._")
        L.append("")

    if hist_ok:
        table("Moved out of Commit", commit_out, lambda x: x[0]["then"]["amt"],
              "Wins are good news; everything else is a hole in the number to explain.")
        table("Moved into Commit", commit_in, lambda x: x[0]["now"]["amt"])
        table("Slipped out of the period", slipped, lambda x: x[0]["then"]["amt"])
        table("Moved into the period (from another period)", pulled, lambda x: x[0]["now"]["amt"])
        table("New deals in the period", new, lambda x: x[0]["now"]["amt"])
        table(f"Won since {t0:%Y-%m-%d}", won, lambda x: x[0]["now"]["amt"])
        table(f"Lost since {t0:%Y-%m-%d}", lost, lambda x: x[0]["now"]["amt"])
        table("Biggest changes on deals still in period", changes,
              lambda x: x[2] if x[2] else x[0]["now"]["amt"])
        if not (commit_out or commit_in or slipped or pulled or new or won or lost or changes):
            L.append(f"_No forecast movement in the last {args.days}d._\n")

    # --- per-owner rollup -------------------------------------------------- #
    quota = load_quota(args.quota) if args.quota else {}
    per = defaultdict(lambda: {"now": defaultdict(float), "then": defaultdict(float), "id": None})
    for d in deals:
        ow = soql_get(d["o"], "Owner.Name", "(unknown owner)")
        per[ow]["id"] = d["o"].get("OwnerId")
        if d["in_now"]:
            per[ow]["now"][d["now"]["cat"]] += d["now"]["amt"]
        if d["in_then"]:
            per[ow]["then"][d["then"]["cat"]] += d["then"]["amt"]
    if per:
        L.append("## By owner\n")
        hdr = "| Owner | Closed | Commit | Best Case | Pipeline | Closed+Commit | Δ WoW |"
        sep = "|---|---:|---:|---:|---:|---:|---:|"
        if quota:
            hdr += " Quota | Attain (Closed) | Closed+Commit / Quota | Gap |"
            sep += "---:|---:|---:|---:|"
        L.append(hdr)
        L.append(sep)

        def fc(v):
            return v["Closed"] + v["Commit"]
        unmatched = []
        for ow in sorted(per, key=lambda x: -fc(per[x]["now"])):
            nw, th = per[ow]["now"], per[ow]["then"]
            row = (f"| {sanitize(ow)} | {money(nw['Closed'])} | {money(nw['Commit'])} | "
                   f"{money(nw['Best Case'])} | {money(nw['Pipeline'])} | {money(fc(nw))} | "
                   f"{signed(fc(nw) - fc(th))} |")
            if quota:
                qv = quota.get((per[ow]["id"] or "").lower()) or quota.get(ow.lower())
                if qv:
                    row += (f" {money(qv)} | {nw['Closed'] / qv * 100:.0f}% | "
                            f"{fc(nw) / qv * 100:.0f}% | {money(max(qv - fc(nw), 0))} |")
                else:
                    row += " — | — | — | — |"
                    unmatched.append(ow)
            L.append(row)
        if unmatched:
            L.append(f"\n_No quota row for: {', '.join(sanitize(u) for u in unmatched[:10])}"
                     + (" …" if len(unmatched) > 10 else "") + "._")
        L.append("")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Forecast call prep — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and needs:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
