#!/usr/bin/env python3
"""Salesforce event ROI — did the events, webinars and trade shows pay off?

The event-focused companion to salesforce-campaign-attribution. Scopes to
campaigns whose Type matches --types (Event / Webinar / Trade Show / Conference by
default) and, for each event, follows the attendees forward:

  * Registered vs attended — CampaignMember Status mix; attended = HasResponded
                             (or Status in --attended-statuses).
  * Lead conversion        — attendee Leads converted since the event started.
  * Meetings booked        — Events created on attendee leads/contacts between the
                             event start and EndDate + --followup-days.
  * Opps created           — Opportunities created on attendee accounts in that
                             same follow-up window: count, pipeline $.
  * Cost                   — ActualCost (else BudgetedCost) per attendee / per opp.
  * Unworked attendees     — attended, but no Task or Event logged on them in the
                             follow-up window: the hand-to-sales list.

Leads with a Needs-attention / All-clear banner: any event that ended more than
--grace-days ago with over --max-unworked-pct of attendees still unworked.
Read-only (SOQL SELECTs). Standard library only. Auth via the `sf` CLI or
SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/events.py --target-org snap-prod
  python3 scripts/events.py --types "Webinar" --followup-days 7
  python3 scripts/events.py --attended-statuses "Attended,Visited Booth" --list-rows 100
"""

import argparse
import datetime as dt
import json
from collections import Counter, defaultdict

from sf_common import SF, parse_sf_dt, soql_get

CAMPAIGN_FIELDS = ["Id", "Name", "Type", "Status", "StartDate", "EndDate",
                   "BudgetedCost", "ActualCost"]
MEMBER_FIELDS = ("Id, CampaignId, Status, HasResponded, LeadId, ContactId, "
                 "Lead.Name, Lead.Company, Lead.IsConverted, Lead.ConvertedDate, "
                 "Lead.ConvertedContactId, Lead.ConvertedAccountId, Lead.Owner.Name, "
                 "Contact.Name, Contact.AccountId, Contact.Account.Name, Contact.Owner.Name")
MEMBER_FIELDS_MIN = "Id, CampaignId, Status, HasResponded, LeadId, ContactId"
CHUNK = 150  # ids per IN (...) clause — keeps the GET URL comfortably short


def available_fields(sf, sobject):
    """Field API names the running user can see on an SObject (empty set if N/A)."""
    try:
        d = sf.get_json(f"/services/data/v{sf.version}/sobjects/{sobject}/describe")
        return {f["name"] for f in d.get("fields", [])}
    except Exception:
        return set()


def chunks(seq, n=CHUNK):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def in_list(ids):
    return ", ".join(f"'{i}'" for i in ids)


def soql_str(s):
    return s.replace("\\", "\\\\").replace("'", "\\'")


def money(v):
    return f"{v:,.0f}"


def ratio(num, den, fmt="{:,.0f}"):
    return fmt.format(num / den) if den else "—"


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


def campaign_cost(c):
    act, bud = c.get("ActualCost") or 0, c.get("BudgetedCost") or 0
    return float(act or bud or 0)


def as_dt(d):
    """date -> aware UTC midnight datetime."""
    return dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc)


def main():
    ap = argparse.ArgumentParser(description="Salesforce event ROI — attendance, follow-up, pipeline per event.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--days", type=int, default=90,
                    help="Events that started or ended in the last N days (default 90).")
    ap.add_argument("--types", default="Event,Webinar,Trade Show,Conference",
                    help="Comma list matched against Campaign.Type with LIKE '%%x%%' "
                         "(default Event,Webinar,Trade Show,Conference).")
    ap.add_argument("--where", default="", help="Extra SOQL filter on Campaign, e.g. \"Owner.Name='Ana'\".")
    ap.add_argument("--followup-days", type=int, default=14,
                    help="Follow-up window after the event's EndDate (default 14).")
    ap.add_argument("--attended-statuses", default="",
                    help="Comma list of CampaignMember Status values meaning 'attended' "
                         "(default: use HasResponded).")
    ap.add_argument("--grace-days", type=int, default=7,
                    help="Only alert on events that ended more than N days ago (default 7).")
    ap.add_argument("--max-unworked-pct", type=float, default=50.0,
                    help="Flag an event if more than this %% of attendees have no follow-up (default 50).")
    ap.add_argument("--list-rows", type=int, default=25, help="Rows in the unworked-attendee list (default 25).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if an event past --grace-days has > --max-unworked-pct unworked attendees.")
    args = ap.parse_args()

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date()
    c0 = (today - dt.timedelta(days=args.days)).isoformat()
    attended_set = {s.strip().lower() for s in args.attended_statuses.split(",") if s.strip()}
    types = [t.strip() for t in args.types.split(",") if t.strip()]
    notes = []

    # 1. Event campaigns in scope.
    have = available_fields(sf, "Campaign")
    fields = [f for f in CAMPAIGN_FIELDS if not have or f in have]
    type_clause = " OR ".join(f"Type LIKE '%{soql_str(t)}%'" for t in types) or "Type != null"
    where = (f"({type_clause}) AND (StartDate >= {c0} OR EndDate >= {c0}) "
             f"AND StartDate <= {today.isoformat()}")
    if args.where:
        where += f" AND ({args.where})"
    events = sf.soql(f"SELECT {', '.join(fields)} FROM Campaign WHERE {where}")
    if have and "ActualCost" not in have and "BudgetedCost" not in have:
        notes.append("Campaign cost fields not visible to this user — cost metrics read 0.")

    # Per-event window: [StartDate, (EndDate or StartDate) + followup].
    win = {}
    for e in events:
        start = dt.date.fromisoformat(e["StartDate"])
        end = dt.date.fromisoformat(e.get("EndDate") or e["StartDate"])
        win[e["Id"]] = (start, end, end + dt.timedelta(days=args.followup_days))
    ids = list(win)

    # 2. Members (full detail, degrading to the bare fields if relationships are hidden).
    members = []
    for ch in chunks(ids):
        q = "SELECT {} FROM CampaignMember WHERE CampaignId IN ({})"
        try:
            members.extend(sf.soql(q.format(MEMBER_FIELDS, in_list(ch))))
        except Exception as e:
            try:
                members.extend(sf.soql(q.format(MEMBER_FIELDS_MIN, in_list(ch))))
                if not any("detail fields" in n for n in notes):
                    notes.append(f"CampaignMember detail fields not readable ({first_line(e)}) — "
                                 "names, conversion and accounts limited.")
            except Exception as e2:
                notes.append(f"CampaignMember not readable ({first_line(e2)}).")
                break

    def attended(m):
        if attended_set:
            return (m.get("Status") or "").lower() in attended_set
        return bool(m.get("HasResponded"))

    def who_ids(m):
        return {x for x in (m.get("LeadId"), m.get("ContactId"),
                            soql_get(m, "Lead.ConvertedContactId", None)) if x}

    def account_id(m):
        return soql_get(m, "Contact.AccountId", None) or soql_get(m, "Lead.ConvertedAccountId", None)

    min_start = min((w[0] for w in win.values()), default=today)
    since = sf.soql_lit(as_dt(min_start))

    # 3. Follow-up activity on attendees (Tasks + Events, by primary WhoId).
    acts = defaultdict(list)  # whoId -> [(created_dt, kind)]
    att_who = set()
    for m in members:
        if attended(m):
            att_who |= who_ids(m)
    for obj, kind in (("Event", "meeting"), ("Task", "task")):
        try:
            for ch in chunks(att_who):
                for a in sf.soql(f"SELECT Id, WhoId, CreatedDate FROM {obj} "
                                 f"WHERE WhoId IN ({in_list(ch)}) AND CreatedDate >= {since}"):
                    d = parse_sf_dt(a.get("CreatedDate"))
                    if d and a.get("WhoId"):
                        acts[a["WhoId"]].append((d, kind))
        except Exception as e:
            notes.append(f"{obj} not readable ({first_line(e)}) — follow-up counts exclude it.")

    # 4. Opportunities created on attendee accounts since the earliest event start.
    accts = {account_id(m) for m in members if attended(m)} - {None}
    opps_by_acct = defaultdict(list)
    try:
        for ch in chunks(accts):
            for o in sf.soql("SELECT Id, Name, AccountId, Amount, IsWon, IsClosed, CreatedDate, CampaignId "
                             f"FROM Opportunity WHERE AccountId IN ({in_list(ch)}) AND CreatedDate >= {since}"):
                opps_by_acct[o["AccountId"]].append(o)
    except Exception as e:
        notes.append(f"Opportunity not readable ({first_line(e)}) — pipeline skipped.")
    if members and not accts and not any("detail fields" in n for n in notes):
        notes.append("No attendee accounts found (attendees are unconverted leads) — opp attribution empty.")

    # 5. Per-event rollup.
    by_event = defaultdict(list)
    for m in members:
        by_event[m.get("CampaignId")].append(m)

    rows, unworked_all = [], []
    for e in events:
        start, end, wend = win[e["Id"]]
        lo, hi = as_dt(start), as_dt(wend + dt.timedelta(days=1))  # inclusive of last day
        ms = by_event.get(e["Id"], [])
        att = [m for m in ms if attended(m)]
        status = Counter(m.get("Status") or "(none)" for m in ms)

        leads = [m for m in att if m.get("LeadId")]
        conv = 0
        for m in leads:
            cd = soql_get(m, "Lead.ConvertedDate", None)
            if soql_get(m, "Lead.IsConverted", False) is True and (not cd or cd >= start.isoformat()):
                conv += 1

        meetings, met, unworked = 0, 0, []
        for m in att:
            hits = [k for w in who_ids(m) for d, k in acts.get(w, []) if lo <= d < hi]
            mt = sum(1 for k in hits if k == "meeting")
            meetings += mt
            met += 1 if mt else 0
            if not hits:
                unworked.append(m)

        opps = {}
        for a in {account_id(m) for m in att} - {None}:
            for o in opps_by_acct.get(a, []):
                d = parse_sf_dt(o.get("CreatedDate"))
                if d and lo <= d < hi:
                    opps[o["Id"]] = o
        pipe = sum(float(o.get("Amount") or 0) for o in opps.values())
        won = sum(float(o.get("Amount") or 0) for o in opps.values() if o.get("IsWon"))
        sourced = sum(1 for o in opps.values() if o.get("CampaignId") == e["Id"])

        cost = campaign_cost(e)
        days_since_end = (today - end).days
        upct = (len(unworked) / len(att) * 100.0) if att else 0.0
        flag = days_since_end > args.grace_days and att and upct > args.max_unworked_pct
        rows.append({"e": e, "start": start, "end": end, "reg": len(ms), "att": len(att),
                     "status": status, "leads": len(leads), "conv": conv, "meetings": meetings,
                     "met": met, "opps": len(opps), "sourced": sourced, "pipe": pipe, "won": won,
                     "cost": cost, "unworked": len(unworked), "upct": upct, "since_end": days_since_end,
                     "flag": bool(flag)})
        if end <= today:  # only hand over attendees of events that have finished
            for m in unworked:
                unworked_all.append((e, end, m))
    flagged = [r for r in rows if r["flag"]]

    tot = Counter()
    for r in rows:
        for k in ("reg", "att", "conv", "leads", "meetings", "opps", "unworked"):
            tot[k] += r[k]
        tot["pipe"] += r["pipe"]
        tot["cost"] += r["cost"]

    att_rule = (f"Status in {{{', '.join(sorted(attended_set))}}}" if attended_set else "HasResponded")
    L = [f"# Salesforce event ROI — {org_label}",
         f"_Events started/ended in last {args.days}d · follow-up window EndDate + {args.followup_days}d · "
         f"attended = {att_rule} · generated {now:%Y-%m-%d %H:%M UTC} · API v{sf.version} · "
         f"{len(events)} event(s)_\n"]
    banner = "⚠️  Needs attention" if flagged else "✅  All clear"
    L.append(f"**{banner}** — {len(flagged)} event(s) ended > {args.grace_days}d ago with "
             f"> {args.max_unworked_pct:.0f}% of attendees unworked · {tot['unworked']:,} unworked attendee(s) total.")
    L.append(f"\n**{tot['att']:,} attended of {tot['reg']:,} registered** "
             f"({ratio(tot['att'] * 100, tot['reg'], '{:.0f}%')}) · {tot['meetings']:,} meeting(s) booked · "
             f"{tot['opps']:,} opp(s) · pipeline **{money(tot['pipe'])}** · spend {money(tot['cost'])} · "
             f"{ratio(tot['cost'], tot['att'])}/attendee · {ratio(tot['cost'], tot['opps'])}/opp.")
    for n in notes:
        L.append(f"- _{n}_")
    L.append("")

    if not events:
        L.append(f"_No campaigns with Type like {', '.join(types)} in scope._")

    # Events needing follow-up (lead with the risk).
    if flagged:
        L.append("## ⚠️ Attendees left unworked\n")
        L.append("| Event | Ended | Days ago | Attended | Unworked | Unworked % |")
        L.append("|---|---|---:|---:|---:|---:|")
        for r in sorted(flagged, key=lambda r: -r["unworked"]):
            L.append(f"| {sanitize(r['e'].get('Name'), 50)} | {r['end']} | {r['since_end']} | "
                     f"{r['att']} | {r['unworked']} | {r['upct']:.0f}% |")
        L.append("")

    # Per-event scorecard.
    if rows:
        rows.sort(key=lambda r: r["end"], reverse=True)
        L.append("## Per-event scorecard\n")
        L.append("| Event | Type | Dates | Registered | Attended | Att% | Lead conv | Meetings | Opps "
                 "| Pipeline | Cost | $/attendee | $/opp | Unworked |")
        L.append("|---|---|---|" + "---:|" * 11)
        for r in rows:
            e = r["e"]
            dates = f"{r['start']}" + (f" → {r['end']}" if r["end"] != r["start"] else "")
            flag = " ⚠️" if r["flag"] else ""
            L.append(f"| {sanitize(e.get('Name'), 45)}{flag} | {sanitize(e.get('Type') or '—')} | {dates} | "
                     f"{r['reg']} | {r['att']} | {ratio(r['att'] * 100, r['reg'], '{:.0f}%')} | "
                     f"{r['conv']}/{r['leads']} | {r['meetings']} | {r['opps']} | {money(r['pipe'])} | "
                     f"{money(r['cost'])} | {ratio(r['cost'], r['att'])} | {ratio(r['cost'], r['opps'])} | "
                     f"{r['unworked']} ({r['upct']:.0f}%) |")
        L.append("\n_Lead conv = attendee Leads converted since the event started / attendee Leads. "
                 "Opps = created on attendee accounts between event start and EndDate + "
                 f"{args.followup_days}d (an opp can count for more than one event)._\n")

        # Status mix per event (registered → attended funnel detail).
        L.append("## Member status mix\n")
        L.append("| Event | Status breakdown |")
        L.append("|---|---|")
        for r in rows:
            mix = " · ".join(f"{sanitize(s)} {n}" for s, n in r["status"].most_common(6)) or "—"
            L.append(f"| {sanitize(r['e'].get('Name'), 45)} | {mix} |")
        L.append("")

    # Hand-to-sales list: unworked attendees, oldest event first (most overdue).
    if unworked_all:
        unworked_all.sort(key=lambda x: (x[1], x[0].get("Name") or ""))
        L.append(f"## Unworked attendees — hand to sales ({len(unworked_all)})\n")
        L.append("| Event | Ended | Attendee | Kind | Company | Owner | Record |")
        L.append("|---|---|---|---|---|---|---|")
        for e, end, m in unworked_all[: args.list_rows]:
            if m.get("ContactId"):
                kind, rec = "Contact", m["ContactId"]
                name = soql_get(m, "Contact.Name")
                comp = soql_get(m, "Contact.Account.Name")
                owner = soql_get(m, "Contact.Owner.Name")
            else:
                kind, rec = "Lead", m.get("LeadId") or "—"
                name = soql_get(m, "Lead.Name")
                comp = soql_get(m, "Lead.Company")
                owner = soql_get(m, "Lead.Owner.Name")
            L.append(f"| {sanitize(e.get('Name'), 35)} | {end} | {sanitize(name, 35)} | {kind} | "
                     f"{sanitize(comp, 35)} | {sanitize(owner, 25)} | {rec} |")
        if len(unworked_all) > args.list_rows:
            L.append(f"\n_+{len(unworked_all) - args.list_rows} more (raise --list-rows)._")
        L.append("")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Event ROI — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and flagged:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
