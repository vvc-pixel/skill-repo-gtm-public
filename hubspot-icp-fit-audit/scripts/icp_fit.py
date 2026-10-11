#!/usr/bin/env python3
"""HubSpot ICP-fit audit: are we filling the funnel with the wrong companies?

Compares the firmographics of companies behind **new contacts** (created in the
last --days) against the companies behind **closed-won deals** (all time, or the
last --won-days). The won-customer distribution is the ICP baseline.

  1. Per dimension — industry, employee bucket, revenue bucket, country, original
     source — share of new leads vs share of won customers (index = over/under-
     indexing), plus deal win rate by segment.
  2. % of new leads missing a company or firmographics.
  3. Off-ICP share — new leads whose company sits in a segment (on the --icp-dims)
     that has **zero** historical wins.
  4. Per acquisition channel (contact hs_analytics_source): volume, off-ICP %,
     missing-firmographics % — the table Claude reads to say which channels bring
     poor-fit leads.

Read-only (Search API, batch reads, v4 association batch reads). Standard library
only. Auth via HUBSPOT_ACCESS_TOKEN (see hs_common.py).

Examples:
  python3 scripts/icp_fit.py
  python3 scripts/icp_fit.py --days 60 --won-days 730
  python3 scripts/icp_fit.py --icp-dims industry,employees,country --max-officp-pct 25
"""

import argparse
import datetime as dt
from collections import Counter, defaultdict

from hs_common import HS

CO_PROPS = ["name", "industry", "numberofemployees", "annualrevenue", "country",
            "hs_analytics_source"]
DIMS = {"industry": "Industry", "employees": "Employees", "revenue": "Annual revenue",
        "country": "Country", "source": "Original source"}
FIRMO = ["industry", "employees", "revenue", "country"]
EMP_BUCKETS = [(10, "1-10"), (50, "11-50"), (200, "51-200"), (500, "201-500"),
               (1000, "501-1000"), (5000, "1001-5000"), (float("inf"), "5001+")]
REV_BUCKETS = [(1e6, "<1M"), (1e7, "1M-10M"), (5e7, "10M-50M"), (1e8, "50M-100M"),
               (1e9, "100M-1B"), (float("inf"), "1B+")]
COUNTRY_ALIASES = {"us": "United States", "usa": "United States", "u.s.": "United States",
                   "u.s.a.": "United States", "united states of america": "United States",
                   "uk": "United Kingdom", "u.k.": "United Kingdom", "gb": "United Kingdom",
                   "great britain": "United Kingdom", "england": "United Kingdom"}
NO_CO = "(no company)"
UNKNOWN = "(unknown)"


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def short_err(e):
    return str(e).splitlines()[0]


def fp1(v):
    return f"{v:.0f}%"


def bucket(v, buckets):
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    return next(lbl for hi, lbl in buckets if n <= hi)


def norm_country(v):
    v = " ".join(str(v or "").split())
    if not v:
        return None
    return COUNTRY_ALIASES.get(v.lower(), v.title() if v.islower() or v.isupper() else v)


def segments(co):
    """Company properties -> {dim: segment or None}."""
    p = co or {}
    return {"industry": p.get("industry") or None,
            "employees": bucket(p.get("numberofemployees"), EMP_BUCKETS),
            "revenue": bucket(p.get("annualrevenue"), REV_BUCKETS),
            "country": norm_country(p.get("country")),
            "source": p.get("hs_analytics_source") or None}


def deal_companies(hs, deal_ids):
    """deal id -> primary company id via v4 association batch read (a read POST)."""
    out, ids = {}, list(deal_ids)
    for i in range(0, len(ids), 100):
        body = {"inputs": [{"id": str(x)} for x in ids[i:i + 100]]}
        res = hs.post_json("/crm/v4/associations/deals/companies/batch/read", body)
        for r in res.get("results", []):
            to = r.get("to") or []
            if not to:
                continue
            # Prefer the Primary association (typeId 5); else the first company.
            prim = next((t for t in to if any(a.get("typeId") == 5 or
                                              (a.get("label") or "").lower() == "primary"
                                              for a in t.get("associationTypes", []))), to[0])
            out[str((r.get("from") or {}).get("id"))] = str(prim.get("toObjectId"))
    return out


def main():
    ap = argparse.ArgumentParser(description="HubSpot ICP-fit audit: new-lead firmographics vs won customers.")
    ap.add_argument("--days", type=int, default=30,
                    help="New contacts created in the last N days (default 30).")
    ap.add_argument("--won-days", type=int,
                    help="Only use deals closed in the last N days as the baseline (default all time).")
    ap.add_argument("--lifecycle", help="Comma list of contact lifecyclestage values to include as "
                                        "'new leads' (default all new contacts).")
    ap.add_argument("--icp-dims", default="industry,employees",
                    help="Dims used for the off-ICP test (default industry,employees). "
                         f"Valid: {','.join(FIRMO + ['source'])}.")
    ap.add_argument("--max-officp-pct", type=float, default=30.0,
                    help="--fail-exit threshold: off-ICP share of classifiable new leads (default 30).")
    ap.add_argument("--min-wins", type=int, default=10,
                    help="Won companies needed for a trustworthy baseline; below it --fail-exit "
                         "won't trip (default 10).")
    ap.add_argument("--max-leads", type=int, default=10000, help="Cap new contacts scanned (default 10000).")
    ap.add_argument("--max-deals", type=int, default=10000, help="Cap closed deals scanned (default 10000).")
    ap.add_argument("--list-rows", type=int, default=15, help="Segments per dimension table (default 15).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if the off-ICP share of new leads exceeds --max-officp-pct.")
    args = ap.parse_args()

    icp_dims = [d.strip().lower() for d in args.icp_dims.split(",") if d.strip()]
    bad = [d for d in icp_dims if d not in DIMS]
    if bad:
        raise SystemExit(f"ERROR: unknown --icp-dims: {', '.join(bad)}. Valid: {', '.join(DIMS)}")

    hs = HS.connect()
    label = hs.portal_label()
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(days=args.days)
    notes = []

    # -- new leads (contacts created in window)
    fg = [{"filters": [{"propertyName": "createdate", "operator": "GTE",
                        "value": str(int(cutoff.timestamp() * 1000))}]}]
    if args.lifecycle:
        fg[0]["filters"].append({"propertyName": "lifecyclestage", "operator": "IN",
                                 "values": [v.strip() for v in args.lifecycle.split(",") if v.strip()]})
    leads = hs.search("contacts", filter_groups=fg,
                      properties=["createdate", "lifecyclestage", "hs_analytics_source",
                                  "associatedcompanyid"],
                      sorts=[{"propertyName": "createdate", "direction": "DESCENDING"}],
                      max_records=args.max_leads)
    if len(leads) >= args.max_leads:
        notes.append(f"new leads capped at {args.max_leads} — shorten --days for a full count")

    # -- closed deals (won + lost) -> companies
    dfg = [{"filters": [{"propertyName": "hs_is_closed", "operator": "EQ", "value": "true"}]}]
    if args.won_days:
        dfg[0]["filters"].append({"propertyName": "closedate", "operator": "GTE",
                                  "value": str(int((now - dt.timedelta(days=args.won_days)).timestamp() * 1000))})
    deals, deal_co = [], {}
    try:
        deals = hs.search("deals", filter_groups=dfg,
                          properties=["hs_is_closed_won", "closedate", "amount"],
                          max_records=args.max_deals)
        if len(deals) >= args.max_deals:
            notes.append(f"closed deals capped at {args.max_deals} — use --won-days to narrow")
        deal_co = deal_companies(hs, [d["id"] for d in deals]) if deals else {}
    except Exception as e:
        notes.append(f"closed deals / associations: not readable ({short_err(e)}) — no ICP baseline")

    # -- company firmographics (one batch read for both sides)
    co_ids = {str(c.get("properties", {}).get("associatedcompanyid"))
              for c in leads if c.get("properties", {}).get("associatedcompanyid")}
    co_ids |= set(deal_co.values())
    companies = {}
    if co_ids:
        try:
            for r in hs.batch_read("companies", sorted(co_ids), properties=CO_PROPS):
                companies[str(r["id"])] = r.get("properties", {})
        except Exception as e:
            notes.append(f"companies: not readable ({short_err(e)}) — needs crm.objects.companies.read")

    # Won baseline: unique won companies; win rate: deal-weighted per segment.
    won_cos, won_n, closed_n = set(), defaultdict(Counter), defaultdict(Counter)
    for d in deals:
        cid = deal_co.get(str(d["id"]))
        if not cid:
            continue
        seg = segments(companies.get(cid))
        is_won = str(d.get("properties", {}).get("hs_is_closed_won")).lower() == "true"
        for dim, v in seg.items():
            closed_n[dim][v or UNKNOWN] += 1
            if is_won:
                won_n[dim][v or UNKNOWN] += 1
        if is_won:
            won_cos.add(cid)
    won_dist = defaultdict(Counter)
    for cid in won_cos:
        for dim, v in segments(companies.get(cid)).items():
            won_dist[dim][v or UNKNOWN] += 1
    n_won = len(won_cos)

    # Lead side: per-lead segments; source comes from the contact itself.
    lead_dist = defaultdict(Counter)
    by_src = defaultdict(Counter)
    no_co = missing_any = classifiable = off = 0
    missing_dim = Counter()
    for c in leads:
        p = c.get("properties", {})
        cid = p.get("associatedcompanyid")
        co = companies.get(str(cid)) if cid else None
        seg = segments(co) if co is not None else {d: None for d in DIMS}
        seg["source"] = p.get("hs_analytics_source") or None
        src = seg["source"] or UNKNOWN
        by_src[src]["leads"] += 1
        for dim, v in seg.items():
            lead_dist[dim][v or (NO_CO if co is None and dim != "source" else UNKNOWN)] += 1
        if co is None:
            no_co += 1
            by_src[src]["missing"] += 1
        else:
            gaps = [d for d in FIRMO if not seg[d]]
            for d in gaps:
                missing_dim[d] += 1
            if gaps:
                missing_any += 1
                by_src[src]["missing"] += 1
        known = [d for d in icp_dims if seg.get(d)]
        if known and n_won:
            classifiable += 1
            by_src[src]["classifiable"] += 1
            if any(won_dist[d].get(seg[d], 0) == 0 for d in known):
                off += 1
                by_src[src]["off"] += 1
    n_leads = len(leads)
    off_pct = (off / classifiable * 100.0) if classifiable else 0.0
    thin = n_won < args.min_wins
    fail = (not thin) and off_pct > args.max_officp_pct

    def pct(n, d):
        return (n / d * 100.0) if d else 0.0

    L = [f"# HubSpot ICP-fit audit — {label}",
         f"_New contacts created in last {args.days}d vs closed-won companies "
         f"({'last ' + str(args.won_days) + 'd' if args.won_days else 'all time'}) · "
         f"generated {now:%Y-%m-%d %H:%M UTC} · off-ICP dims: {', '.join(icp_dims)}_\n"]
    if thin:
        banner = "⚠️  Thin ICP baseline"
    else:
        banner = "⚠️  Off-ICP inflow" if fail else "✅  Inflow matches ICP"
    L.append(f"**{banner}** — {fp1(off_pct)} of classifiable new leads are off-ICP "
             f"({off}/{classifiable}; threshold {args.max_officp_pct:.0f}%) · "
             f"{n_leads:,} new lead(s) · {n_won:,} won compan(ies) · "
             f"{pct(no_co, n_leads):.0f}% no company · "
             f"{pct(missing_any, n_leads - no_co):.0f}% of the rest missing firmographics.")
    if thin:
        L.append(f"- _Only {n_won} won compan(ies) (< --min-wins {args.min_wins}); off-ICP is "
                 "directional only and --fail-exit will not trip._")
    for n in notes:
        L.append(f"- _{n}_")
    L.append("")

    # Channel table first — it's where the interpretation happens.
    if by_src:
        won_src = won_dist["source"]
        L.append("## By acquisition channel (contact original source)\n")
        L.append("| Source | New leads | % of leads | Off-ICP % | Missing firmo % | Won cos | % of wins |")
        L.append("|---|---:|---:|---:|---:|---:|---:|")
        for src, c in sorted(by_src.items(), key=lambda x: x[1]["leads"], reverse=True)[: args.list_rows]:
            offp = fp1(pct(c["off"], c["classifiable"])) if c["classifiable"] else "—"
            L.append(f"| {sanitize(src, 40)} | {c['leads']:,} | {pct(c['leads'], n_leads):.0f}% | "
                     f"{offp} | {pct(c['missing'], c['leads']):.0f}% | {won_src.get(src, 0):,} | "
                     f"{pct(won_src.get(src, 0), n_won):.0f}% |")
        L.append("")

    if n_leads:
        L.append("## Firmographic completeness (new leads)\n")
        L.append("| Field | Missing | % of new leads with a company |")
        L.append("|---|---:|---:|")
        L.append(f"| Associated company | {no_co:,} | {pct(no_co, n_leads):.0f}% of all |")
        for d in FIRMO:
            L.append(f"| {DIMS[d]} | {missing_dim[d]:,} | {pct(missing_dim[d], n_leads - no_co):.0f}% |")
        L.append("")

    for dim in ["industry", "employees", "revenue", "country", "source"]:
        segs = set(lead_dist[dim]) | set(won_dist[dim])
        if not segs:
            continue
        rows = []
        for s in segs:
            ln, wn = lead_dist[dim].get(s, 0), won_dist[dim].get(s, 0)
            ls, ws = pct(ln, n_leads), pct(wn, n_won)
            idx = (ls / ws * 100.0) if ws else None
            cl = closed_n[dim].get(s, 0)
            wr = pct(won_n[dim].get(s, 0), cl) if cl else None
            rows.append((s, ln, ls, wn, ws, idx, wr, cl))
        # Biggest lead segments first so the inflow story leads.
        rows.sort(key=lambda r: (r[1], r[3]), reverse=True)
        L.append(f"## {DIMS[dim]}" + (" — off-ICP dim" if dim in icp_dims else "") + "\n")
        if dim == "source":
            L.append("_Leads use the contact's original source; wins use the company's._\n")
        L.append("| Segment | New leads | Lead share | Won cos | Won share | Index | Win rate (closed) |")
        L.append("|---|---:|---:|---:|---:|---:|---:|")
        for s, ln, ls, wn, ws, idx, wr, cl in rows[: args.list_rows]:
            known = s not in (NO_CO, UNKNOWN)
            if known and wn == 0 and ln and n_won:
                idx_s = "🚩 no wins"
            else:
                idx_s = f"{idx:.0f}" if idx is not None else "—"
            wr_s = f"{wr:.0f}% ({cl})" if wr is not None else "—"
            L.append(f"| {sanitize(s, 40)} | {ln:,} | {ls:.1f}% | {wn:,} | {ws:.1f}% | {idx_s} | {wr_s} |")
        if len(rows) > args.list_rows:
            L.append(f"\n_+{len(rows) - args.list_rows} more segment(s) (raise --list-rows)._")
        L.append("")
    L.append("_Index = lead share ÷ won share × 100 (>100 over-indexed vs ICP, <100 under). "
             "Win rate = won ÷ closed deals for companies in the segment._")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>ICP fit — {html.escape(label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and fail:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
