#!/usr/bin/env python3
"""HubSpot lead-funnel leakage — where do leads stall?

Reads the contact `lifecyclestage` change history (like hubspot-deal-movement does
for deals) to measure the funnel as transitions, not a snapshot:

  * Stage entries   — contacts entering each stage (subscriber → lead → MQL → SQL
                      → opportunity → customer) in the last --days vs the prior
                      --days.
  * Conversion      — of each period's cohort entering a stage, the share that
                      reached the next stage / any later stage since.
  * Time in stage   — median days from entering a stage to leaving it, plus how
                      many are still sitting there.
  * MQL SLA         — MQLs (entered this period, still MQL) older than --sla-hours
                      with no owner, or no sales activity / contact since becoming
                      MQL (`hs_last_sales_activity_timestamp`, `notes_last_contacted`).
  * By source       — the same entries + conversion split by `hs_analytics_source`.

Leads with a Needs-attention / All-clear banner on unworked MQLs past SLA, then
names the leakiest stage. Read-only. Standard library only. Auth via
HUBSPOT_ACCESS_TOKEN (see hs_common.py).

Examples:
  python3 scripts/funnel.py
  python3 scripts/funnel.py --days 7 --sla-hours 4
  python3 scripts/funnel.py --days 90 --list-rows 100
"""

import argparse
import datetime as dt
import json
from collections import Counter, defaultdict
from statistics import median

from hs_common import HS, parse_hs_dt, owner_name

# HubSpot's default lifecycle stages (internal values), in funnel order.
DEFAULT_STAGES = ["subscriber", "lead", "marketingqualifiedlead", "salesqualifiedlead",
                  "opportunity", "customer"]
SHORT = {"subscriber": "Subscriber", "lead": "Lead", "marketingqualifiedlead": "MQL",
         "salesqualifiedlead": "SQL", "opportunity": "Opportunity", "customer": "Customer"}
NON_FUNNEL = {"evangelist", "other"}
MQL = "marketingqualifiedlead"
BASE_PROPS = ["firstname", "lastname", "email", "company", "lifecyclestage",
              "hubspot_owner_id", "hs_analytics_source", "createdate",
              "hs_last_sales_activity_timestamp", "notes_last_contacted"]


def date_prop(stage):
    """'Became a <stage> date' property — legacy name for default stages, v2 for custom."""
    if stage in DEFAULT_STAGES:
        return f"hs_lifecyclestage_{stage}_date"
    return f"hs_v2_date_entered_{stage}"


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def first_line(e):
    """Compact one-line error: 'HTTP 400: INVALID_TYPE: sObject type ... not supported'."""
    lines = str(e).splitlines()
    head = lines[0].split(" for ")[0] if lines else ""
    body = " ".join(lines[1:]).strip()
    try:
        j = json.loads(body)
        j = j[0] if isinstance(j, list) and j else j
        code = j.get("errorCode") or j.get("category") or ""
        body = f"{code}: {j.get('message', '')}".strip(": ")
    except (ValueError, AttributeError):
        pass
    return (f"{head}: {body}" if body else head)[:160]


def pct(n, d):
    return f"{n / d * 100:.0f}%" if d else "—"


def pretty_source(s):
    return s.replace("_", " ").title() if s else "(unknown)"


def funnel_stages(hs, notes):
    """Ordered funnel stage ids + labels from the lifecyclestage property options."""
    try:
        prop = hs.get_json("/crm/v3/properties/contacts/lifecyclestage")
        opts = [o for o in prop.get("options", []) if not o.get("hidden")]
    except Exception as e:
        notes.append(f"lifecyclestage options not readable ({first_line(e)}) — using default stages.")
        opts = []
    if not opts:
        return DEFAULT_STAGES, dict(SHORT)
    opts.sort(key=lambda o: o.get("displayOrder", 0))
    stages = [o["value"] for o in opts if o.get("value") and o["value"] not in NON_FUNNEL]
    labels = {o["value"]: SHORT.get(o["value"], o.get("label") or o["value"]) for o in opts}
    return stages, labels


def timeline(contact, hist, stages):
    """Ascending [(ts, stage)] of lifecycle entries — from property history, topped
    up with the per-stage 'became X date' properties for stages history lacks."""
    p = contact.get("properties", {})
    tl, seen = [], set()
    prev = None
    for e in sorted(hist, key=lambda e: parse_hs_dt(e.get("timestamp")) or dt.datetime.min.replace(
            tzinfo=dt.timezone.utc)):
        v, ts = e.get("value"), parse_hs_dt(e.get("timestamp"))
        if not v or ts is None or v == prev:
            prev = v or prev
            continue
        tl.append((ts, v))
        seen.add(v)
        prev = v
    for s in stages:
        ts = parse_hs_dt(p.get(date_prop(s)))
        if s not in seen and ts is not None:
            tl.append((ts, s))
    tl.sort(key=lambda x: x[0])
    return tl


def main():
    ap = argparse.ArgumentParser(description="HubSpot lead-funnel leakage from lifecyclestage history.")
    ap.add_argument("--days", type=int, default=30,
                    help="Period length in days; compared with the prior period of equal length (default 30).")
    ap.add_argument("--sla-hours", type=float, default=24,
                    help="An MQL must be owned and worked within this many hours (default 24).")
    ap.add_argument("--max-contacts", type=int, default=10000,
                    help="Cap contacts scanned per stage search (HubSpot search hard-caps at 10000).")
    ap.add_argument("--list-rows", type=int, default=25, help="Rows in the unworked-MQL list (default 25).")
    ap.add_argument("--top-sources", type=int, default=12, help="Rows in the by-source table (default 12).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if any MQL is unworked beyond --sla-hours.")
    args = ap.parse_args()

    hs = HS.connect()
    label = hs.portal_label()
    notes = []
    try:
        owners = hs.owners()
    except Exception as e:
        owners = {}
        notes.append(f"owners not readable ({first_line(e)}) — showing owner ids.")
    stages, labels = funnel_stages(hs, notes)
    idx = {s: i for i, s in enumerate(stages)}

    now = dt.datetime.now(dt.timezone.utc)
    cut1 = now - dt.timedelta(days=args.days)
    cut2 = now - dt.timedelta(days=2 * args.days)

    def period(ts):
        if ts >= cut1:
            return "cur"
        if ts >= cut2:
            return "prior"
        return None

    # 1. Contacts that entered any funnel stage in the two periods — one search per
    #    stage-date property (each gets its own 10k cap), unioned by id.
    props = BASE_PROPS + [date_prop(s) for s in stages]
    contacts = {}
    for s in stages:
        fg = [{"filters": [{"propertyName": date_prop(s), "operator": "GTE",
                            "value": str(int(cut2.timestamp() * 1000))}]}]
        try:
            res = hs.search("contacts", filter_groups=fg, properties=props,
                            sorts=[{"propertyName": date_prop(s), "direction": "DESCENDING"}],
                            max_records=args.max_contacts)
        except Exception as e:
            notes.append(f"{labels.get(s, s)}: entry-date search failed ({first_line(e)}) — "
                         "stage counted only via other stages' history.")
            continue
        if len(res) >= args.max_contacts:
            notes.append(f"{labels.get(s, s)}: hit the {args.max_contacts}-contact search cap — "
                         "counts are a floor; shorten --days.")
        for c in res:
            contacts[c["id"]] = c

    # 2. lifecyclestage history (batch read with history is limited to 50 per call).
    hist = {}
    ids = list(contacts)
    try:
        for i in range(0, len(ids), 50):
            for r in hs.batch_read("contacts", ids[i:i + 50], properties_with_history=["lifecyclestage"]):
                hist[r["id"]] = (r.get("propertiesWithHistory", {}) or {}).get("lifecyclestage", [])
    except Exception as e:
        notes.append(f"lifecyclestage history not readable ({first_line(e)}) — "
                     "using 'became X date' properties only.")

    # 3. Per-stage cohorts, conversion, and time-in-stage.
    entered = {p: Counter() for p in ("cur", "prior")}
    nxt = {p: Counter() for p in ("cur", "prior")}
    later = {p: Counter() for p in ("cur", "prior")}
    dwell = defaultdict(list)       # stage -> [days in stage] for exits
    stuck = defaultdict(list)       # stage -> [days so far] still in stage
    src_entered = defaultdict(Counter)   # source -> stage -> entries (cur)
    src_later = defaultdict(Counter)     # source -> stage -> reached later (cur)
    mql_entry = {}                  # contact id -> MQL entry ts (cur period)

    for cid, c in contacts.items():
        p = c.get("properties", {})
        tl = timeline(c, hist.get(cid, []), stages)
        src = p.get("hs_analytics_source") or ""
        counted = set()
        for i, (ts, s) in enumerate(tl):
            if s not in idx:
                continue
            per = period(ts)
            # Exit = next entry into a different stage; conversion = any later
            # entry into a stage further down the funnel.
            exit_ts = next((t for t, v in tl[i + 1:] if v != s), None)
            ups = [v for t, v in tl[i + 1:] if v in idx and idx[v] > idx[s]]
            if per:
                if exit_ts:
                    dwell[s].append((exit_ts - ts).total_seconds() / 86400)
                elif p.get("lifecyclestage") == s:
                    stuck[s].append((now - ts).total_seconds() / 86400)
            if not per or (per, s) in counted:
                continue
            counted.add((per, s))
            entered[per][s] += 1
            if ups:
                later[per][s] += 1
            if any(idx[v] == idx[s] + 1 for v in ups):
                nxt[per][s] += 1
            if per == "cur":
                src_entered[src][s] += 1
                if ups:
                    src_later[src][s] += 1
                if s == MQL:
                    mql_entry[cid] = ts

    # 4. MQL SLA: entered MQL this period, still MQL, older than SLA, and unowned or
    #    no sales activity / contact since becoming MQL.
    unworked = []
    if MQL not in idx:
        notes.append("No 'marketingqualifiedlead' lifecycle stage in this portal — MQL SLA check skipped.")
    for cid, ts in mql_entry.items():
        p = contacts[cid].get("properties", {})
        if p.get("lifecyclestage") != MQL:
            continue
        age_h = (now - ts).total_seconds() / 3600
        if age_h < args.sla_hours:
            continue
        acts = [parse_hs_dt(p.get(k)) for k in ("hs_last_sales_activity_timestamp", "notes_last_contacted")]
        touched = any(a and a >= ts for a in acts)
        reasons = []
        if not p.get("hubspot_owner_id"):
            reasons.append("no owner")
        if not touched:
            reasons.append("no activity since MQL")
        if reasons:
            last = max((a for a in acts if a), default=None)
            unworked.append({"c": contacts[cid], "ts": ts, "age_h": age_h,
                             "reason": ", ".join(reasons), "last": last})
    unworked.sort(key=lambda u: -u["age_h"])

    # Leakiest stage: lowest reached-later rate, on the (more mature) prior cohort
    # when it has enough volume, else the current one.
    leak = None
    for s in stages[:-1]:
        per = "prior" if entered["prior"][s] >= 5 else "cur"
        n = entered[per][s]
        if n >= 5:
            rate = later[per][s] / n
            if leak is None or rate < leak[1]:
                leak = (s, rate, per, n)

    L = [f"# HubSpot lead-funnel leakage — {label}",
         f"_Period: last {args.days}d vs prior {args.days}d · MQL SLA {args.sla_hours:g}h · "
         f"generated {now:%Y-%m-%d %H:%M UTC} · {len(contacts)} contact(s) with stage entries_\n"]
    banner = "⚠️  Needs attention" if unworked else "✅  All clear"
    L.append(f"**{banner}** — {len(unworked)} MQL(s) unworked beyond the {args.sla_hours:g}h SLA "
             f"(of {len(mql_entry)} new MQL(s) this period).")
    if leak:
        s, rate, per, n = leak
        L.append(f"\n**Biggest leak: {labels.get(s, s)}** — only {rate * 100:.0f}% of the "
                 f"{'prior' if per == 'prior' else 'current'}-period cohort ({n}) reached a later stage.")
    for n in notes:
        L.append(f"- _{n}_")
    L.append("")

    # Unworked MQLs (lead with the risk).
    if unworked:
        L.append(f"## ⚠️ Unworked MQLs past SLA ({len(unworked)})\n")
        L.append("| Contact | Email | Company | Source | Owner | MQL since | Hours | Last sales touch | Why |")
        L.append("|---|---|---|---|---|---|---:|---|---|")
        for u in unworked[: args.list_rows]:
            p = u["c"].get("properties", {})
            name = " ".join(x for x in (p.get("firstname"), p.get("lastname")) if x) or f"contact {u['c']['id']}"
            L.append(f"| {sanitize(name, 30)} | {sanitize(p.get('email') or '—', 35)} | "
                     f"{sanitize(p.get('company') or '—', 25)} | {pretty_source(p.get('hs_analytics_source'))} | "
                     f"{sanitize(owner_name(owners, p.get('hubspot_owner_id')), 25)} | "
                     f"{u['ts']:%Y-%m-%d %H:%M} | {u['age_h']:.0f} | "
                     f"{u['last'].strftime('%Y-%m-%d') if u['last'] else '—'} | {u['reason']} |")
        if len(unworked) > args.list_rows:
            L.append(f"\n_+{len(unworked) - args.list_rows} more (raise --list-rows)._")
        L.append("")

    # Funnel table.
    if contacts:
        L.append("## Funnel by stage\n")
        L.append("| Stage | Entered | Prior | Δ | → next | → any later | → later (prior) "
                 "| Median days in stage | Still in stage |")
        L.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
        for s in stages:
            ec, ep = entered["cur"][s], entered["prior"][s]
            last = s == stages[-1]
            med = f"{median(dwell[s]):.1f}" if dwell[s] else "—"
            st = f"{len(stuck[s])} (med {median(stuck[s]):.0f}d)" if stuck[s] else "0"
            L.append(f"| {labels.get(s, s)} | {ec} | {ep} | {ec - ep:+d} | "
                     f"{'—' if last else pct(nxt['cur'][s], ec)} | {'—' if last else pct(later['cur'][s], ec)} | "
                     f"{'—' if last else pct(later['prior'][s], ep)} | {med} | {st} |")
        L.append("\n_Conversion = share of the period's entry cohort that has since reached the next "
                 "(or any later) stage; HubSpot lets contacts skip stages, so read “any later” as the "
                 "true pass-through. Recent cohorts are still maturing — compare to the prior column._\n")
    else:
        L.append("_No contacts entered a lifecycle stage in either period._\n")

    # By source (current period).
    if src_entered:
        cols = [s for s in stages if any(src_entered[x][s] for x in src_entered)]
        conv_cols = [s for s in ("lead", MQL) if s in cols] or cols[:1]
        L.append("## By original source (current period)\n")
        L.append("| Source | " + " | ".join(labels.get(s, s) for s in cols)
                 + "".join(f" | {labels.get(s, s)} → later" for s in conv_cols) + " |")
        L.append("|---|" + "---:|" * (len(cols) + len(conv_cols)))
        srcs = sorted(src_entered, key=lambda x: -sum(src_entered[x].values()))
        for x in srcs[: args.top_sources]:
            L.append(f"| {pretty_source(x)} | " + " | ".join(str(src_entered[x][s]) for s in cols)
                     + "".join(f" | {pct(src_later[x][s], src_entered[x][s])}" for s in conv_cols) + " |")
        if len(srcs) > args.top_sources:
            L.append(f"\n_+{len(srcs) - args.top_sources} more source(s)._")
        L.append("")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Lead funnel leakage — {html.escape(label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and unworked:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
