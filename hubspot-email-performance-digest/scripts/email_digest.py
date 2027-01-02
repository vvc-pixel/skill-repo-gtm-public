#!/usr/bin/env python3
"""Weekly HubSpot marketing-email performance digest.

For every marketing email published in the last --days, computes sent, delivered,
open rate, click rate, CTOR, bounce rate, unsubscribe rate, and spam reports, then
compares each against the portal's median over the trailing --baseline-days:

  1. Threshold breaches — sends over --max-unsub-pct / --max-bounce-pct.
  2. Bad outliers — unsub / bounce / spam well above the portal median.
  3. Best performers and underperformers — by click rate (not opens: Apple MPP).
  4. Roll-ups by campaign and by email type.

Stats come from the Marketing Emails API v3 (`/marketing/v3/emails?includeStats=true`);
if an email arrives without stats, falls back to `/marketing/v3/emails/statistics/list`
per email. A 403 (missing scope / Marketing Hub tier) degrades to a note.

Read-only. Standard library only. Auth via HUBSPOT_ACCESS_TOKEN (see hs_common.py).

Examples:
  python3 scripts/email_digest.py
  python3 scripts/email_digest.py --days 14 --baseline-days 180
  python3 scripts/email_digest.py --max-unsub-pct 0.3 --fail-exit
"""

import argparse
import datetime as dt
import statistics
import urllib.parse
from collections import defaultdict

from hs_common import HS, parse_hs_dt

# metric key -> (label, higher-is-bad)
METRICS = {
    "open_rate": ("Open", False), "click_rate": ("Click", False), "ctor": ("CTOR", False),
    "bounce_rate": ("Bounce", True), "unsub_rate": ("Unsub", True), "spam_rate": ("Spam", True),
}
BAD = ["unsub_rate", "bounce_rate", "spam_rate"]
# Absolute floors (%) a bad metric must also clear before it counts as an outlier,
# so one spam report on a send against a 0% median doesn't flag.
FLOOR = {"unsub_rate": 0.1, "bounce_rate": 0.5, "spam_rate": 0.05}
# Counter names vary slightly between the v3 stats payload and the statistics API.
ALIASES = {
    "sent": ("sent",), "delivered": ("delivered",), "open": ("open", "opened"),
    "click": ("click", "clicked"), "bounce": ("bounce", "bounced"),
    "unsub": ("unsubscribed", "unsubscribe"), "spam": ("spamreport", "spamReport", "spam"),
}


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def short_err(e):
    return str(e).splitlines()[0]


def iso(d):
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def get_paged(hs, path, params, max_items=None, key="results"):
    """GET a non-CRM endpoint that pages with `paging.next.after`."""
    out, after = [], None
    while True:
        q = dict(params)
        if after:
            q["after"] = after
        res = hs.get_json(f"{path}?{urllib.parse.urlencode(q)}")
        out.extend(res.get(key, []))
        after = (res.get("paging", {}).get("next", {}) or {}).get("after")
        if not after or (max_items and len(out) >= max_items):
            break
    return out[:max_items] if max_items else out


def counters_of(payload):
    """Pull a normalized counter dict out of whichever stats shape we got."""
    if not payload:
        return None
    c = (payload.get("counters")
         or (payload.get("aggregate") or {}).get("counters")
         or (payload.get("stats") or {}).get("counters")
         or (payload.get("statistics") or {}).get("counters"))
    if not c:
        return None
    out = {}
    for k, names in ALIASES.items():
        out[k] = next((float(c[n]) for n in names if c.get(n) is not None), 0.0)
    return out


def fetch_emails(hs, since, cap, notes):
    """List marketing emails touched since `since`, with stats when available.

    `updatedAfter` is a safe superset filter (updatedAt >= publishDate); retried
    without it, then without includeStats, if the portal rejects the params.
    """
    attempts = [{"limit": 100, "includeStats": "true", "updatedAfter": iso(since)},
                {"limit": 100, "includeStats": "true"},
                {"limit": 100}]
    last = None
    for params in attempts:
        try:
            rows = get_paged(hs, "/marketing/v3/emails", params, max_items=cap)
            if "includeStats" not in params:
                notes.append("includeStats rejected — stats fetched per email from statistics/list")
            if len(rows) >= cap:
                notes.append(f"emails: capped at --max-emails {cap}; older sends may be missing "
                             "from the baseline")
            return rows
        except Exception as e:
            last = e
            if "HTTP 403" in str(e) or "HTTP 401" in str(e):
                break
    notes.append(f"marketing emails: not readable ({short_err(last)}) — needs the `content` / "
                 "`marketing-email` scope and Marketing Hub")
    return None


def stats_fallback(hs, eid, start, end):
    """Per-email stats via the statistics endpoint (degrades to None)."""
    q = urllib.parse.urlencode({"emailIds": eid, "startTimestamp": iso(start),
                                "endTimestamp": iso(end)})
    try:
        return counters_of(hs.get_json(f"/marketing/v3/emails/statistics/list?{q}"))
    except Exception:
        return None


def sent_at(e):
    """When the email went out: `publishDate` is only the scheduled time, `publishedAt` the publish time."""
    dates = [parse_hs_dt(e.get(k)) for k in ("publishDate", "publishedAt")]
    return max((d for d in dates if d), default=None)


def rates(c):
    sent, deliv = c["sent"], c["delivered"] or c["sent"]

    def r(n, d):
        return (n / d * 100.0) if d else None
    return {"sent": int(sent), "delivered": int(c["delivered"]), "opens": int(c["open"]),
            "clicks": int(c["click"]), "unsubs": int(c["unsub"]), "spam": int(c["spam"]),
            "bounces": int(c["bounce"]),
            "open_rate": r(c["open"], deliv), "click_rate": r(c["click"], deliv),
            "ctor": r(c["click"], c["open"]), "bounce_rate": r(c["bounce"], sent),
            "unsub_rate": r(c["unsub"], deliv), "spam_rate": r(c["spam"], deliv)}


def median_of(rows, key):
    vals = [r[key] for r in rows if r.get(key) is not None]
    return statistics.median(vals) if vals else None


def fp(v, digits=2):
    return f"{v:.{digits}f}%" if v is not None else "—"


def main():
    ap = argparse.ArgumentParser(description="Weekly HubSpot marketing-email performance digest.")
    ap.add_argument("--days", type=int, default=7,
                    help="Report emails published in the last N days (default 7).")
    ap.add_argument("--baseline-days", type=int, default=90,
                    help="Trailing window for the portal-median baseline (default 90).")
    ap.add_argument("--min-sends", type=int, default=100,
                    help="Ignore emails sent to fewer people than this for medians/flags (default 100).")
    ap.add_argument("--outlier-pct", type=float, default=50.0,
                    help="Flag a metric this%% above/below the baseline median (default 50).")
    ap.add_argument("--max-unsub-pct", type=float, default=0.5,
                    help="Unsubscribe-rate threshold, %% of delivered (default 0.5).")
    ap.add_argument("--max-bounce-pct", type=float, default=2.0,
                    help="Bounce-rate threshold, %% of sent (default 2.0).")
    ap.add_argument("--types", help="Comma list of email types to include, e.g. BATCH_EMAIL,AB_EMAIL "
                                    "(default all).")
    ap.add_argument("--max-emails", type=int, default=3000, help="Cap emails listed (default 3000).")
    ap.add_argument("--max-stat-calls", type=int, default=300,
                    help="Cap per-email statistics fallback calls (default 300).")
    ap.add_argument("--list-rows", type=int, default=25, help="Rows per detail table (default 25).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if any send exceeds --max-unsub-pct or --max-bounce-pct, "
                         "or this window's stats couldn't be read.")
    args = ap.parse_args()

    hs = HS.connect()
    label = hs.portal_label()
    now = dt.datetime.now(dt.timezone.utc)
    cur_start = now - dt.timedelta(days=args.days)
    base_start = now - dt.timedelta(days=max(args.baseline_days, args.days))
    types = {t.strip().upper() for t in args.types.split(",")} if args.types else None
    notes = []

    emails = fetch_emails(hs, base_start, args.max_emails, notes)
    sends, stat_calls, no_stats, unread = [], 0, 0, 0
    for e in emails or []:
        pub = sent_at(e)
        if "DRAFT" in (e.get("state") or "") or pub is None or pub < base_start or pub > now:
            continue
        etype = (e.get("type") or e.get("emailType") or "?").upper()
        if types and etype not in types:
            continue
        c = counters_of(e.get("stats") or e.get("statistics") or {})
        if c is None and stat_calls < args.max_stat_calls:
            stat_calls += 1
            c = stats_fallback(hs, e.get("id"), pub, now)
        if c is None:
            no_stats += 1
            unread += pub >= cur_start
            continue
        if not (c["sent"] or c["delivered"]):
            continue  # published, but nothing has gone out yet
        row = rates(c)
        row.update({"id": e.get("id"), "name": e.get("name") or e.get("subject") or e.get("id"),
                    "subject": e.get("subject"), "type": etype, "published": pub,
                    "campaign": e.get("campaignName") or e.get("campaign") or "(no campaign)",
                    "recent": pub >= cur_start})
        sends.append(row)
    if no_stats:
        notes.append(f"{no_stats} published email(s) had no readable stats, {unread} in this window (skipped)")
    incomplete = emails is None or unread > 0

    recent = [s for s in sends if s["recent"]]
    # Size by sent, not delivered: a send that mostly bounced must still be flagged.
    sized = [s for s in sends if s["sent"] >= args.min_sends]
    # Baseline excludes the current window so this week's sends don't anchor
    # their own median — unless the portal sends too rarely for that.
    baseline = [s for s in sized if not s["recent"]]
    base_lbl = f"{len(baseline)} send(s) in the prior {args.baseline_days - args.days}d"
    if len(baseline) < 3:
        baseline = sized
        base_lbl = f"{len(baseline)} send(s) incl. this window (thin history)"
    med = {k: median_of(baseline, k) for k in METRICS}

    breaches, bad, best, worst = [], [], [], []
    k_up = 1 + args.outlier_pct / 100.0
    k_dn = 1 - args.outlier_pct / 100.0
    for s in recent:
        if s["sent"] < args.min_sends:
            continue
        why = []
        if s["unsub_rate"] is not None and s["unsub_rate"] > args.max_unsub_pct:
            why.append(f"unsub {fp(s['unsub_rate'])} > {args.max_unsub_pct}%")
        if s["bounce_rate"] is not None and s["bounce_rate"] > args.max_bounce_pct:
            why.append(f"bounce {fp(s['bounce_rate'])} > {args.max_bounce_pct}%")
        if why:
            breaches.append((s, why))
        hot = [METRICS[m][0] for m in BAD
               if s[m] is not None and med[m] is not None and s[m] >= max(med[m] * k_up, FLOOR[m])]
        if hot:
            bad.append((s, hot))
        if s["click_rate"] is not None and med["click_rate"]:
            if s["click_rate"] >= med["click_rate"] * k_up:
                best.append(s)
            elif s["click_rate"] <= med["click_rate"] * k_dn:
                worst.append(s)
    # Worst first within each risk list; best by click rate.
    breaches.sort(key=lambda x: (x[0]["unsub_rate"] or 0) + (x[0]["bounce_rate"] or 0), reverse=True)
    bad.sort(key=lambda x: (len(x[1]), x[0]["unsub_rate"] or 0), reverse=True)
    best.sort(key=lambda s: s["click_rate"], reverse=True)
    worst.sort(key=lambda s: s["click_rate"])

    tot = defaultdict(float)
    for s in recent:
        for k in ("sent", "delivered", "opens", "clicks", "bounces", "unsubs", "spam"):
            tot[k] += s[k]
    agg = rates({"sent": tot["sent"], "delivered": tot["delivered"], "open": tot["opens"],
                 "click": tot["clicks"], "bounce": tot["bounces"], "unsub": tot["unsubs"],
                 "spam": tot["spam"]})

    L = [f"# HubSpot marketing-email digest — {label}",
         f"_Published in last {args.days}d · baseline: median of {base_lbl} "
         f"(sent ≥ {args.min_sends}) · generated {now:%Y-%m-%d %H:%M UTC}_\n"]
    needs = len(breaches) + len(bad)
    banner = "⚠️  Needs attention" if needs else "⚠️  Incomplete" if incomplete else "✅  All clear"
    L.append(f"**{banner}** — {len(breaches)} send(s) over unsub/bounce thresholds, "
             f"{len(bad)} with unsub/bounce/spam well above median · {len(best)} standout(s).")
    if recent:
        L.append(f"\n{len(recent)} send(s) · {int(tot['sent']):,} sent · {int(tot['delivered']):,} delivered · "
                 f"click {fp(agg['click_rate'])} (median {fp(med['click_rate'])}) · "
                 f"CTOR {fp(agg['ctor'])} · unsub {fp(agg['unsub_rate'])} · "
                 f"bounce {fp(agg['bounce_rate'])} · {int(tot['spam'])} spam report(s).")
    elif not incomplete:
        L.append("\n**No marketing emails published in the window.**")
    for n in notes:
        L.append(f"- _{n}_")
    L.append("")

    def send_table(title, rows, extra=None):
        if not rows:
            return
        L.append(f"## {title} ({len(rows)})\n")
        head = "| Email | Type | Delivered | Click | CTOR | Unsub | Bounce | Spam |"
        L.append(head + (" Why |" if extra else ""))
        L.append("|---|---|---:|---:|---:|---:|---:|---:|" + ("---|" if extra else ""))
        for item in rows[: args.list_rows]:
            s, why = (item if isinstance(item, tuple) else (item, None))
            line = (f"| {sanitize(s['name'], 50)} | {s['type']} | {s['delivered']:,} | "
                    f"{fp(s['click_rate'])} | {fp(s['ctor'], 1)} | {fp(s['unsub_rate'])} | "
                    f"{fp(s['bounce_rate'])} | {s['spam']} |")
            if extra:
                line += f" {sanitize(', '.join(why or []))} |"
            L.append(line)
        if len(rows) > args.list_rows:
            L.append(f"\n_+{len(rows) - args.list_rows} more._")
        L.append("")

    send_table("🔴 Over unsub / bounce thresholds", breaches, extra=True)
    send_table(f"⚠️ Unsub / bounce / spam ≥ {args.outlier_pct:.0f}% above median", bad, extra=True)
    send_table(f"🏆 Best performers (click ≥ {args.outlier_pct:.0f}% above median)", best)
    send_table(f"▼ Underperformers (click ≥ {args.outlier_pct:.0f}% below median)", worst)

    if recent:
        L.append("## Window vs baseline median\n")
        L.append("| Metric | This window (pooled) | Window median | Baseline median |")
        L.append("|---|---:|---:|---:|")
        rsized = [s for s in recent if s["sent"] >= args.min_sends]
        for k, (lbl, _) in METRICS.items():
            d = 1 if k == "ctor" else 2
            L.append(f"| {lbl} rate | {fp(agg[k], d)} | {fp(median_of(rsized, k), d)} | {fp(med[k], d)} |")
        L.append("")

        for key, title in (("campaign", "By campaign"), ("type", "By email type")):
            groups = defaultdict(lambda: defaultdict(float))
            for s in recent:
                g = groups[s[key]]
                g["n"] += 1
                for k in ("sent", "delivered", "opens", "clicks", "bounces", "unsubs", "spam"):
                    g[k] += s[k]
            L.append(f"## {title}\n")
            L.append("| Group | Sends | Delivered | Click | CTOR | Unsub | Bounce | Spam |")
            L.append("|---|---:|---:|---:|---:|---:|---:|---:|")
            for name, g in sorted(groups.items(), key=lambda x: x[1]["delivered"], reverse=True)[: args.list_rows]:
                r = rates({"sent": g["sent"], "delivered": g["delivered"], "open": g["opens"],
                           "click": g["clicks"], "bounce": g["bounces"], "unsub": g["unsubs"],
                           "spam": g["spam"]})
                L.append(f"| {sanitize(name, 50)} | {int(g['n'])} | {int(g['delivered']):,} | "
                         f"{fp(r['click_rate'])} | {fp(r['ctor'], 1)} | {fp(r['unsub_rate'])} | "
                         f"{fp(r['bounce_rate'])} | {int(g['spam'])} |")
            L.append("")

        L.append("## All sends in window\n")
        L.append("| Published | Email | Campaign | Sent | Delivered | Open | Click | CTOR | Unsub | Bounce | Spam |")
        L.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|")
        allr = sorted(recent, key=lambda s: s["published"], reverse=True)
        for s in allr[: args.list_rows]:
            small = " ·small" if s["sent"] < args.min_sends else ""
            L.append(f"| {s['published']:%Y-%m-%d} | {sanitize(s['name'], 45)}{small} | "
                     f"{sanitize(s['campaign'], 30)} | {s['sent']:,} | {s['delivered']:,} | "
                     f"{fp(s['open_rate'], 1)} | {fp(s['click_rate'])} | {fp(s['ctor'], 1)} | "
                     f"{fp(s['unsub_rate'])} | {fp(s['bounce_rate'])} | {s['spam']} |")
        if len(allr) > args.list_rows:
            L.append(f"\n_+{len(allr) - args.list_rows} more (raise --list-rows)._")
        L.append("\n_Open rate is inflated by Apple Mail Privacy Protection — judge engagement by "
                 "click rate and CTOR._")
        L.append("")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Email digest — {html.escape(label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and (breaches or incomplete):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
