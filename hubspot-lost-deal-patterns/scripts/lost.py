#!/usr/bin/env python3
"""HubSpot lost-deal patterns — why are we losing?

Pulls deals that closed-lost in the last --days (and the prior equal period for
comparison) and slices them every structured way that matters:

  1. Headline          — lost count + amount this period vs prior (% delta),
     flagged as a spike at/above --spike-pct.
  2. By lost reason    — `closed_lost_reason` (and `hs_closed_lost_reason` when
     the portal has it), normalized for grouping.
  3. By lost-from stage — the stage each deal was in right before it moved to
     closed-lost, read from `dealstage` property history (as in deal-movement).
  4. By owner, amount bucket, and deal age (createdate → closedate).
  5. Term hint + worksheet — a stdlib unigram/bigram pass over the free-text
     reasons (a *hint*), then the raw reason text + deal name per deal so the
     caller (Claude) can cluster losses into real semantic themes.

Read-only. Standard library only. Auth via HUBSPOT_ACCESS_TOKEN (see hs_common.py).

Examples:
  python3 scripts/lost.py
  python3 scripts/lost.py --days 30 --pipeline default
  python3 scripts/lost.py --fail-exit --spike-pct 50
"""

import argparse
import datetime as dt
from collections import defaultdict

from hs_common import HS, parse_hs_dt, owner_name
import topics

PROPS = ["dealname", "dealstage", "pipeline", "amount", "closedate", "createdate",
         "hubspot_owner_id", "closed_lost_reason", "hs_closed_lost_reason"]
REASON_PROPS = ["closed_lost_reason", "hs_closed_lost_reason"]
AMOUNT_BUCKETS = [("< 5k", 0), ("5k–25k", 5000), ("25k–100k", 25000),
                  ("100k–500k", 100000), ("> 500k", 500000)]
AGE_BUCKETS = [("< 30d", 0), ("30–90d", 30), ("90–180d", 90), ("180–365d", 180), ("> 365d", 365)]


def fmt_amount(v):
    try:
        return f"{float(v):,.0f}"
    except (TypeError, ValueError):
        return "—"


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def bucket(v, buckets):
    if v is None:
        return None
    lbl = buckets[0][0]
    for name, lo in buckets:
        if v >= lo:
            lbl = name
    return lbl


def sparkbar(n, mx, width=20):
    return "█" * round(width * n / mx) if mx else ""


def reason_key(text):
    """Group free-text reasons loosely: case/whitespace/punctuation-insensitive."""
    t = " ".join(str(text or "").lower().replace(".", " ").split())
    return t or "(blank)"


def lost_from(history, lost_ids):
    """From a newest-first dealstage history, the newest non-closed-lost stage id.

    That's the stage the deal was in right before it (most recently) moved to
    closed-lost. None if the history never shows a non-lost stage (created lost).
    """
    seen_lost = False
    for e in history:
        v = e.get("value")
        if v in lost_ids:
            seen_lost = True
            continue
        if seen_lost:
            return v
    return None


def main():
    ap = argparse.ArgumentParser(description="HubSpot closed-lost deal patterns (why are we losing?).")
    ap.add_argument("--days", type=int, default=90,
                    help="Period in days; compared to the prior equal period (default 90).")
    ap.add_argument("--pipeline", help="Restrict to a single pipeline id (default all).")
    ap.add_argument("--spike-pct", type=float, default=25.0,
                    help="Flag (and --fail-exit) when lost amount rose at/above this %% vs prior (default 25).")
    ap.add_argument("--top-groups", type=int, default=15, help="Rows per breakdown table (default 15).")
    ap.add_argument("--top-terms", type=int, default=20, help="Rows in the term-hint table (default 20).")
    ap.add_argument("--list-rows", type=int, default=80,
                    help="Max deals in the lost-reason worksheet (default 80, largest first).")
    ap.add_argument("--desc-chars", type=int, default=240,
                    help="Truncate each free-text reason in the worksheet (default 240).")
    ap.add_argument("--max-deals", type=int, default=10000,
                    help="Cap deals scanned (HubSpot search hard-caps at 10000).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if lost amount spiked vs the prior period.")
    args = ap.parse_args()

    hs = HS.connect()
    label = hs.portal_label()
    owners = hs.owners()
    pipelines = hs.pipeline_stages("deals")
    notes = []

    # Closed-lost stage ids (closed and not won), optionally for one pipeline.
    lost_ids, stage_label = set(), {}
    for pid, p in pipelines.items():
        for sid, meta in p["stages"].items():
            stage_label[sid] = meta["label"]
            if meta["closed"] and not meta["won"] and (not args.pipeline or pid == args.pipeline):
                lost_ids.add(sid)

    # Which reason properties exist on this portal. A failed lookup (missing
    # property, or no schema scope) isn't fatal — values on the deals win below.
    reason_props = []
    for rp in REASON_PROPS:
        try:
            hs.get_json(f"/crm/v3/properties/deals/{rp}")
            reason_props.append(rp)
        except Exception:
            pass

    now = dt.datetime.now(dt.timezone.utc)
    cur0 = now - dt.timedelta(days=args.days)
    pri0 = now - dt.timedelta(days=2 * args.days)

    deals = []
    if lost_ids:
        fg = [{"filters": [
            {"propertyName": "closedate", "operator": "GTE", "value": str(int(pri0.timestamp() * 1000))},
            {"propertyName": "closedate", "operator": "LTE", "value": str(int(now.timestamp() * 1000))},
            {"propertyName": "dealstage", "operator": "IN", "values": sorted(lost_ids)}]}]
        if args.pipeline:
            fg[0]["filters"].append({"propertyName": "pipeline", "operator": "EQ", "value": args.pipeline})
        deals = hs.search("deals", filter_groups=fg, properties=PROPS,
                          sorts=[{"propertyName": "closedate", "direction": "DESCENDING"}],
                          max_records=args.max_deals)
        if len(deals) >= args.max_deals:
            notes.append(f"Hit the {args.max_deals}-deal cap — narrow with --pipeline or --days.")
    else:
        notes.append("No closed-lost stages found in the deal pipelines visible to this token.")

    # Lost-from stage via dealstage history.
    hist_by_id = {}
    if deals:
        try:
            for r in hs.batch_read("deals", [d["id"] for d in deals], properties_with_history=["dealstage"]):
                hist_by_id[r["id"]] = r.get("propertiesWithHistory", {}).get("dealstage", [])
        except Exception as e:
            notes.append(f"dealstage history read failed ({str(e).splitlines()[0]}) — lost-from stage unknown.")

    # Normalize each deal into a flat row tagged with its period.
    rows = {"cur": [], "pri": []}
    for d in deals:
        p = d.get("properties", {})
        cd = parse_hs_dt(p.get("closedate"))
        if cd is None or cd < pri0:
            continue
        per = "cur" if cd >= cur0 else "pri"
        cr = parse_hs_dt(p.get("createdate"))
        age = (cd - cr).days if cr else None
        amt = num(p.get("amount"))
        h = hist_by_id.get(d["id"])
        if h is None:
            frm = "(unknown)"
        else:
            sid = lost_from(h, lost_ids)
            frm = stage_label.get(sid, sid) if sid else "(created lost)"
        rows[per].append({
            "id": d["id"], "name": p.get("dealname") or "(unnamed)", "amount": amt,
            "owner": owner_name(owners, p.get("hubspot_owner_id")),
            "from": frm, "age": age, "closed": cd.date().isoformat(),
            "reason": p.get("closed_lost_reason") or "",
            "hs_reason": p.get("hs_closed_lost_reason") or "",
            "amount_bucket": bucket(amt, AMOUNT_BUCKETS) or "(no amount)",
            "age_bucket": bucket(age, AGE_BUCKETS) or "(unknown)",
        })
    cur, pri = rows["cur"], rows["pri"]
    cur_amt = sum(r["amount"] or 0 for r in cur)
    pri_amt = sum(r["amount"] or 0 for r in pri)
    amt_pct = ((cur_amt - pri_amt) / pri_amt * 100.0) if pri_amt else (100.0 if cur_amt else 0.0)
    cnt_pct = ((len(cur) - len(pri)) / len(pri) * 100.0) if pri else (100.0 if cur else 0.0)
    spiked = cur_amt > pri_amt and amt_pct >= args.spike_pct
    if any(r["reason"] for r in cur + pri) and "closed_lost_reason" not in reason_props:
        reason_props.insert(0, "closed_lost_reason")
    if "closed_lost_reason" not in reason_props:
        notes.append("Deal property `closed_lost_reason` not found — reason breakdown unavailable.")
    if "hs_closed_lost_reason" in reason_props and not any(r["hs_reason"] for r in cur + pri):
        reason_props.remove("hs_closed_lost_reason")  # exists but unused — don't print an empty table
    elif any(r["hs_reason"] for r in cur + pri) and "hs_closed_lost_reason" not in reason_props:
        reason_props.append("hs_closed_lost_reason")
    blank = sum(1 for r in cur if not (r["reason"] or r["hs_reason"]))

    L = [f"# HubSpot lost-deal patterns — {label}",
         f"_Closed-lost in last {args.days}d ({cur0.date()} → {now.date()}) vs prior {args.days}d · "
         f"generated {now:%Y-%m-%d %H:%M UTC} · {len(cur)} lost this period, {len(pri)} prior"
         + (f" · pipeline {args.pipeline}" if args.pipeline else "") + "_\n"]
    arrow = "▲" if cur_amt > pri_amt else ("▼" if cur_amt < pri_amt else "▬")
    banner = "⚠️  Loss spike" if spiked else "✅  No loss spike"
    L.append(f"**{banner}** — lost amount **{fmt_amount(cur_amt)}** vs {fmt_amount(pri_amt)} prior "
             f"({arrow} {amt_pct:+.0f}%); {len(cur)} deal(s) vs {len(pri)} ({cnt_pct:+.0f}%).")
    if cur:
        L.append(f"\n{blank} of {len(cur)} lost deal(s) ({blank / len(cur) * 100:.0f}%) have no lost reason recorded.")
    for n in notes:
        L.append(f"- _{n}_")
    L.append("")

    def breakdown(title, key, order=None, top=None):
        """Group cur vs prior by row[key]: deals + amount, sorted by current amount."""
        g = defaultdict(lambda: [0, 0.0, 0, 0.0])
        for per, bucket_rows in (("cur", cur), ("pri", pri)):
            off = 0 if per == "cur" else 2
            for r in bucket_rows:
                v = key(r) if callable(key) else r[key]
                g[v][off] += 1
                g[v][off + 1] += r["amount"] or 0
        if not g:
            return
        keys = order(g) if order else sorted(g, key=lambda k: (-g[k][1], -g[k][0]))
        keys = [k for k in keys if k in g]
        mx = max(v[1] for v in g.values()) or 1
        L.append(f"## {title}\n")
        L.append("| Group | Deals | Lost amount | Prior deals | Prior amount | Δ deals | |")
        L.append("|---|---:|---:|---:|---:|---:|---|")
        shown = keys[:top] if top else keys
        for k in shown:
            c, a, pc, pa = g[k]
            L.append(f"| {sanitize(k, 60)} | {c} | {fmt_amount(a)} | {pc} | {fmt_amount(pa)} | "
                     f"{c - pc:+d} | {sparkbar(a, mx)} |")
        if len(keys) > len(shown):
            L.append(f"\n_+{len(keys) - len(shown)} more group(s) (raise --top-groups)._")
        L.append("")

    if cur or pri:
        # Display the most common original spelling for each normalized reason.
        spelling = defaultdict(lambda: defaultdict(int))
        for r in cur + pri:
            for f in ("reason", "hs_reason"):
                spelling[(f, reason_key(r[f]))][sanitize(r[f]) or "(blank)"] += 1

        def label_for(f):
            return lambda r: max(spelling[(f, reason_key(r[f]))].items(), key=lambda x: x[1])[0]
        if "closed_lost_reason" in reason_props:
            breakdown("By lost reason (`closed_lost_reason`)", label_for("reason"), top=args.top_groups)
        if "hs_closed_lost_reason" in reason_props:
            breakdown("By lost reason (`hs_closed_lost_reason`)", label_for("hs_reason"), top=args.top_groups)
        breakdown("By stage lost from (dealstage history)", "from", top=args.top_groups)
        breakdown("By owner", "owner", top=args.top_groups)
        breakdown("By amount bucket", "amount_bucket",
                  order=lambda g: [b for b, _ in AMOUNT_BUCKETS] + ["(no amount)"])
        breakdown("By deal age at loss (created → closed)", "age_bucket",
                  order=lambda g: [b for b, _ in AGE_BUCKETS] + ["(unknown)"])

    def text(r):
        return f"{r['reason']}. {r['hs_reason']}".strip(". ")

    if cur:
        terms = topics.trending([text(r) for r in cur], [text(r) for r in pri], top=args.top_terms)
        L.append("## Lost-reason terms (keyword pass — a hint, cluster semantically below)\n")
        if terms:
            L.append("| Term | This period | Prior | New? |")
            L.append("|---|---:|---:|---|")
            for term, rcount, pcount, _score, is_new in terms:
                L.append(f"| {term} | {rcount} | {pcount} | {'🆕' if is_new else ''} |")
        else:
            L.append("_Not enough free-text reason to surface terms._")
        L.append("")

        L.append("## Lost deals for theme clustering")
        L.append("_Read the reason text + deal name below and cluster losses into ~5–10 real themes "
                 "(price, competitor, no decision, timing, product gap, champion left, …). For each "
                 "give deal count + lost amount, and say which themes grew vs the prior period._\n")
        shown = sorted(cur, key=lambda r: -(r["amount"] or 0))[: args.list_rows]
        L.append("| Deal | Amount | Owner | Lost from | Age | Closed | Lost reason |")
        L.append("|---|---:|---|---|---:|---|---|")
        for r in shown:
            reason = " / ".join(x for x in (r["reason"], r["hs_reason"]) if x) or "(none)"
            L.append(f"| {sanitize(r['name'], 50)} | {fmt_amount(r['amount'])} | {sanitize(r['owner'], 25)} | "
                     f"{sanitize(r['from'], 30)} | {r['age'] if r['age'] is not None else '—'} | "
                     f"{r['closed']} | {sanitize(reason, args.desc_chars)} |")
        if len(cur) > len(shown):
            L.append(f"\n_+{len(cur) - len(shown)} more lost deal(s) not shown (raise --list-rows)._")
        L.append("")

        # Prior-period reasons, compact, so theme growth can be judged.
        pr = [r for r in pri if r["reason"] or r["hs_reason"]]
        if pr:
            L.append(f"### Prior-period lost reasons ({len(pr)} with text, for comparison)\n")
            for r in sorted(pr, key=lambda r: -(r["amount"] or 0))[: args.list_rows]:
                reason = " / ".join(x for x in (r["reason"], r["hs_reason"]) if x)
                L.append(f"- {fmt_amount(r['amount'])} · {sanitize(r['name'], 40)} — "
                         f"{sanitize(reason, args.desc_chars)}")
            L.append("")
    else:
        L.append("_No closed-lost deals this period._")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Lost-deal patterns — {html.escape(label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and spiked:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
