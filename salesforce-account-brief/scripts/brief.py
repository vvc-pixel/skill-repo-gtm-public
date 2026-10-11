#!/usr/bin/env python3
"""Salesforce account brief — meeting in an hour, brief me.

Pulls everything worth knowing about one Account into a single worksheet:

  * Snapshot       — core Account fields (type, industry, size, owner, location).
  * Key contacts   — ranked by title seniority + recent activity.
  * Opportunities  — open deals and deals closed in the last --days.
  * Open cases     — by priority, escalations flagged.
  * Recent activity — the last --activities Tasks + Events on the account.
  * Gong calls     — if the Gong managed package is installed (Gong__ namespace,
                     discovered at runtime like gong-conversation-insights), the
                     most recent calls tied to the account or its opportunities.

A short heads-up banner leads with what could bite in the meeting (escalated or
high-priority cases, past-due deals, no recent touch). You (Claude) then write
the one-page brief: who they are, where the relationship stands, what's open,
and what to ask.

Read-only (describe + SOQL SELECTs). Standard library only. Auth via the `sf`
CLI or SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/brief.py --account "Acme Corp" --target-org snap-prod
  python3 scripts/brief.py --account 001Ab00000XyZ12AAB
  python3 scripts/brief.py --account Acme --days 180 --activities 25
"""

import argparse
import datetime as dt
import re
from collections import Counter

from sf_common import SF, parse_sf_dt, soql_get

ACCOUNT_FIELDS = ["Id", "Name", "Type", "Industry", "AnnualRevenue", "NumberOfEmployees",
                  "Website", "Phone", "BillingCity", "BillingState", "BillingCountry",
                  "Rating", "AccountSource", "Owner.Name", "Parent.Name", "CreatedDate",
                  "LastActivityDate", "Description"]
CONTACT_FIELDS = ["Id", "Name", "Title", "Department", "Email", "Phone",
                  "LastActivityDate", "CreatedDate"]
OPP_FIELDS = ["Id", "Name", "StageName", "Amount", "CloseDate", "Probability",
              "ForecastCategoryName", "IsClosed", "IsWon", "Type", "NextStep",
              "LastActivityDate", "Owner.Name"]
CASE_FIELDS = ["Id", "CaseNumber", "Subject", "Priority", "Status", "IsEscalated",
               "CreatedDate", "Owner.Name"]
TASK_FIELDS = ["Id", "Subject", "ActivityDate", "CreatedDate", "TaskSubtype", "Type",
               "Status", "Owner.Name", "Who.Name", "Description"]
EVENT_FIELDS = ["Id", "Subject", "ActivityDate", "StartDateTime", "CreatedDate", "Type",
                "Owner.Name", "Who.Name", "Description"]

# Title keywords → seniority points (first match wins, so order matters).
SENIORITY = [(r"\b(chief|ceo|cfo|cto|coo|cio|cro|cmo|ciso|president|founder)\b", 5),
             (r"\b(svp|evp|vp|vice president|owner|partner)\b", 4),
             (r"\b(head|director)\b", 3),
             (r"\b(manager|principal|lead)\b", 2)]
PRIORITY_RANK = {"critical": 0, "urgent": 0, "high": 1, "medium": 2, "low": 3}
HOT_PRIORITIES = {"critical", "urgent", "high"}
QUIET_DAYS = 30


def money(v):
    return f"{v:,.0f}"


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def soql_str(s):
    return s.replace("\\", "\\\\").replace("'", "\\'")


def short_err(e):
    return sanitize(str(e).splitlines()[0], 120)


def describe(sf, sobject):
    return sf.get_json(f"/services/data/v{sf.version}/sobjects/{sobject}/describe")


def available_fields(sf, sobject):
    """Field + relationship names the running user can see (None if describe fails)."""
    try:
        d = describe(sf, sobject)
    except Exception:
        return None
    have = set()
    for f in d.get("fields", []):
        have.add(f["name"])
        if f.get("relationshipName"):
            have.add(f["relationshipName"])
    return have


def selectable(desired, have):
    if have is None:
        return list(desired)
    return [f for f in desired if f.split(".")[0] in have]


def to_date(v):
    if not v:
        return None
    s = str(v)
    if "T" in s:
        d = parse_sf_dt(s)
        return d.astimezone(dt.timezone.utc).date() if d else None
    try:
        return dt.date.fromisoformat(s[:10])
    except ValueError:
        return None


def ago(d, today):
    if not d:
        return "never"
    n = (today - d).days
    return "today" if n == 0 else (f"{n}d ago" if n > 0 else f"in {-n}d")


def seniority(title):
    t = (title or "").lower()
    for pat, pts in SENIORITY:
        if re.search(pat, t):
            return pts
    return 0


# --- Gong discovery (same heuristics as gong-conversation-insights/gong.py) -- #
def _kw(field, words):
    blob = (field["name"] + " " + (field.get("label") or "")).lower()
    return any(w in blob for w in words)


def pick_field(fields, types, words, exclude=()):
    cand = [f for f in fields if f["type"] in types and not _kw(f, exclude)]
    for w in words:
        for f in cand:
            if w in (f["name"] + " " + (f.get("label") or "")).lower():
                return f["name"]
    return None


def map_gong_fields(desc):
    fields = desc.get("fields", [])
    names = {f["name"] for f in fields}
    title = pick_field(fields, {"string", "textarea"}, ["title", "subject", "name"]) \
        or ("Name" if "Name" in names else None)
    when = pick_field(fields, {"datetime"}, ["start", "scheduled", "occurred", "call", "date"]) \
        or pick_field(fields, {"date"}, ["start", "scheduled", "occurred", "call", "date"])
    dur = pick_field(fields, {"double", "int", "currency"}, ["duration", "length", "talk"])
    dur_unit = "min" if (dur and "min" in dur.lower()) else "sec"
    account = pick_field(fields, {"reference"}, ["account"])
    opp = pick_field(fields, {"reference"}, ["opportunit"])
    owner = "OwnerId" if "OwnerId" in names else None
    return {"title": title, "when": when, "dur": dur, "dur_unit": dur_unit,
            "account": account, "opp": opp, "owner": owner}


def find_gong_call_object(sf, ns, override=None):
    """→ (call_object or None, note). Mirrors gong.py's namespace + name heuristics."""
    if override:
        return override, None
    objs = sf.get_json(f"/services/data/v{sf.version}/sobjects/").get("sobjects", [])
    gong = sorted((o["name"] for o in objs if o.get("name", "").startswith(ns + "__")))
    if not gong:
        return None, f"Gong managed package not detected (no `{ns}__` objects) — call section skipped."
    BAD = ("participant", "snippet", "comment", "topic", "action", "tracker",
           "highlight", "user", "team", "scorecard", "question")
    cands = [n for n in gong if any(w in n.lower() for w in ("call", "conversation"))
             and not any(b in n.lower() for b in BAD)]
    return (cands[0] if cands else gong[0]), None


def resolve_account(sf, spec, fields, notes):
    if re.fullmatch(r"001[A-Za-z0-9]{12}([A-Za-z0-9]{3})?", spec):
        rows = sf.soql(f"SELECT {', '.join(fields)} FROM Account WHERE Id = '{spec}'")
        if not rows:
            raise SystemExit(f"ERROR: no Account with Id {spec}.")
        return rows[0]
    rows = sf.soql(f"SELECT {', '.join(fields)} FROM Account WHERE Name LIKE '%{soql_str(spec)}%' "
                   "ORDER BY LastModifiedDate DESC LIMIT 20")
    if not rows:
        raise SystemExit(f"ERROR: no Account name matches {spec!r}.")
    exact = [r for r in rows if (r.get("Name") or "").lower() == spec.lower()]
    pick = exact[0] if exact else rows[0]
    others = [r for r in rows if r["Id"] != pick["Id"]]
    if others:
        notes.append(f"{len(others)} other account(s) match {spec!r}: "
                     + ", ".join(f"{sanitize(r.get('Name'), 40)} ({r['Id']})" for r in others[:5])
                     + (" …" if len(others) > 5 else "") + " — re-run with --account <Id> to pick one.")
    return pick


def main():
    ap = argparse.ArgumentParser(description="Salesforce one-page account brief worksheet.")
    ap.add_argument("--account", required=True, help="Account Id (001…) or a name to search for.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--days", type=int, default=90,
                    help="Lookback for recently closed opps (default 90).")
    ap.add_argument("--contacts", type=int, default=8, help="Key contacts to show (default 8).")
    ap.add_argument("--activities", type=int, default=15, help="Recent Tasks+Events to show (default 15).")
    ap.add_argument("--max-calls", type=int, default=10, help="Recent Gong calls to show (default 10).")
    ap.add_argument("--namespace", default="Gong", help="Gong managed-package namespace prefix (default Gong).")
    ap.add_argument("--call-object", help="Skip Gong discovery; use this object API name.")
    ap.add_argument("--list-rows", type=int, default=15, help="Rows per opp/case table (default 15).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Accepted for uniformity with the other skills; a brief is on-demand and always exits 0.")
    args = ap.parse_args()

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date()
    since = today - dt.timedelta(days=args.days)
    notes = []

    acct = resolve_account(sf, args.account.strip(),
                           selectable(ACCOUNT_FIELDS, available_fields(sf, "Account")), notes)
    aid = acct["Id"]

    def safe(label, fn):
        """Run a section query; on failure note it and return [] so the brief continues."""
        try:
            return fn()
        except Exception as e:
            notes.append(f"{label} unavailable ({short_err(e)}).")
            return []

    # --- contacts ---------------------------------------------------------- #
    contacts = safe("Contacts", lambda: sf.soql(
        f"SELECT {', '.join(selectable(CONTACT_FIELDS, available_fields(sf, 'Contact')))} "
        f"FROM Contact WHERE AccountId = '{aid}' ORDER BY LastActivityDate DESC NULLS LAST LIMIT 200"))

    # --- opportunities ----------------------------------------------------- #
    ofields = ", ".join(selectable(OPP_FIELDS, available_fields(sf, "Opportunity")))
    open_opps = safe("Open opportunities", lambda: sf.soql(
        f"SELECT {ofields} FROM Opportunity WHERE AccountId = '{aid}' AND IsClosed = false "
        "ORDER BY CloseDate"))
    closed_opps = safe("Closed opportunities", lambda: sf.soql(
        f"SELECT {ofields} FROM Opportunity WHERE AccountId = '{aid}' AND IsClosed = true "
        f"AND CloseDate >= {since.isoformat()} ORDER BY CloseDate DESC"))

    # --- cases ------------------------------------------------------------- #
    cases = safe("Cases", lambda: sf.soql(
        f"SELECT {', '.join(selectable(CASE_FIELDS, available_fields(sf, 'Case')))} FROM Case "
        f"WHERE AccountId = '{aid}' AND IsClosed = false ORDER BY CreatedDate DESC"))
    cases.sort(key=lambda c: (0 if c.get("IsEscalated") else 1,
                              PRIORITY_RANK.get((c.get("Priority") or "").lower(), 9),
                              c.get("CreatedDate") or ""))

    # --- activity (Task.AccountId / Event.AccountId cover contact + opp activity) #
    acts = []
    for obj, desired in (("Task", TASK_FIELDS), ("Event", EVENT_FIELDS)):
        fl = selectable(desired, available_fields(sf, obj))
        for r in safe(f"{obj}s", lambda: sf.soql(
                f"SELECT {', '.join(fl)} FROM {obj} WHERE AccountId = '{aid}' "
                f"ORDER BY ActivityDate DESC NULLS LAST, CreatedDate DESC LIMIT {args.activities}")):
            r["_obj"] = obj
            r["_when"] = to_date(r.get("StartDateTime") or r.get("ActivityDate") or r.get("CreatedDate"))
            if obj == "Event":
                r["_kind"] = "Meeting"
            else:
                sub = r.get("TaskSubtype")
                r["_kind"] = sub if sub and sub != "Task" else (r.get("Type") or "Task")
            acts.append(r)
    acts.sort(key=lambda r: r["_when"] or dt.date.min, reverse=True)
    acts = acts[: args.activities]
    touched = Counter(soql_get(r, "Who.Name", None) for r in acts)
    touched.pop(None, None)

    # --- Gong calls (optional) --------------------------------------------- #
    calls, call_obj, gfm = [], None, None
    try:
        call_obj, gnote = find_gong_call_object(sf, args.namespace.rstrip("_"), args.call_object)
        if gnote:
            notes.append(gnote)
        if call_obj:
            gfm = map_gong_fields(describe(sf, call_obj))
            when = gfm["when"] or "CreatedDate"
            sel = ["Id"] + [gfm[k] for k in ("title", "when", "dur", "account", "opp") if gfm[k]]
            if gfm["owner"]:
                sel += ["Owner.Name"]
            sel = list(dict.fromkeys(sel))
            opp_ids = [o["Id"] for o in open_opps + closed_opps]
            if gfm["account"]:
                link = f"{gfm['account']} = '{aid}'"
            elif gfm["opp"] and opp_ids:
                link = f"{gfm['opp']} IN ({', '.join(repr(i) for i in opp_ids[:150])})"
            else:
                link = None
                notes.append(f"`{call_obj}` has no Account/Opportunity link field this brief can use.")
            if link:
                calls = sf.soql(f"SELECT {', '.join(sel)} FROM {call_obj} WHERE {link} "
                                f"ORDER BY {when} DESC LIMIT {args.max_calls}")
    except Exception as e:
        notes.append(f"Gong calls unavailable ({short_err(e)}).")

    # --- heads-up items ---------------------------------------------------- #
    heads = []
    hot = [c for c in cases if c.get("IsEscalated")
           or (c.get("Priority") or "").lower() in HOT_PRIORITIES]
    if hot:
        heads.append(f"{len(hot)} escalated/high-priority open case(s)")
    past = [o for o in open_opps if to_date(o.get("CloseDate")) and to_date(o.get("CloseDate")) < today]
    if past:
        heads.append(f"{len(past)} open opp(s) past their close date")
    last_touch = to_date(acct.get("LastActivityDate")) or (acts[0]["_when"] if acts else None)
    if not last_touch or (today - last_touch).days >= QUIET_DAYS:
        heads.append(f"no logged activity in {QUIET_DAYS}+ days (last: {ago(last_touch, today)})")
    lost = [o for o in closed_opps if not o.get("IsWon")]
    if lost:
        heads.append(f"{len(lost)} opp(s) lost in the last {args.days}d")

    open_val = sum((o.get("Amount") or 0) for o in open_opps)
    won_val = sum((o.get("Amount") or 0) for o in closed_opps if o.get("IsWon"))

    # --- report ------------------------------------------------------------ #
    L = [f"# Account brief — {sanitize(acct.get('Name'))}",
         f"_{org_label} · Account {aid} · generated {now:%Y-%m-%d %H:%M UTC} · API v{sf.version}_\n"]
    if heads:
        L.append("**⚠️  Heads-up** — " + "; ".join(heads) + ".")
    else:
        L.append("**✅  No red flags** — no hot cases, no past-due deals, recently touched.")
    L.append(f"{len(open_opps)} open opp(s) worth {money(open_val)} · won {money(won_val)} in the last "
             f"{args.days}d · {len(cases)} open case(s) · last activity {ago(last_touch, today)}.")
    for n in notes:
        L.append(f"- _{n}_")
    L.append("")

    # Snapshot.
    L.append("## Snapshot\n")
    L.append("| Field | Value |")
    L.append("|---|---|")
    loc = ", ".join(x for x in (acct.get("BillingCity"), acct.get("BillingState"),
                                acct.get("BillingCountry")) if x)
    snap = [("Type", acct.get("Type")), ("Industry", acct.get("Industry")),
            ("Annual revenue", money(acct["AnnualRevenue"]) if acct.get("AnnualRevenue") else None),
            ("Employees", f"{acct['NumberOfEmployees']:,}" if acct.get("NumberOfEmployees") else None),
            ("Location", loc or None), ("Website", acct.get("Website")), ("Phone", acct.get("Phone")),
            ("Rating", acct.get("Rating")), ("Source", acct.get("AccountSource")),
            ("Account owner", soql_get(acct, "Owner.Name", None)),
            ("Parent", soql_get(acct, "Parent.Name", None)),
            ("In CRM since", (acct.get("CreatedDate") or "")[:10] or None)]
    for k, v in snap:
        if v:
            L.append(f"| {k} | {sanitize(v)} |")
    if acct.get("Description"):
        L.append(f"\n> {sanitize(acct['Description'], 500)}")
    L.append("")

    # Key contacts: seniority + recency + appearing in recent activity.
    if contacts:
        def cscore(c):
            la = to_date(c.get("LastActivityDate"))
            rec = 0
            if la:
                n = (today - la).days
                rec = 3 if n <= 30 else 2 if n <= 90 else 1 if n <= 365 else 0
            return seniority(c.get("Title")) + rec + min(touched.get(c.get("Name"), 0), 3)
        ranked = sorted(contacts, key=lambda c: (cscore(c), c.get("LastActivityDate") or ""), reverse=True)
        L.append(f"## Key contacts (top {min(args.contacts, len(ranked))} of {len(contacts)})\n")
        L.append("| Name | Title | Email | Last activity |")
        L.append("|---|---|---|---|")
        for c in ranked[: args.contacts]:
            L.append(f"| {sanitize(c.get('Name'))} | {sanitize(c.get('Title') or '—', 50)} | "
                     f"{sanitize(c.get('Email') or '—')} | {ago(to_date(c.get('LastActivityDate')), today)} |")
        L.append("")
    else:
        L.append("## Key contacts\n\n_No contacts on this account._\n")

    # Opportunities.
    def opp_table(rows, closed):
        L.append("| Opportunity | Stage | Amount | Close | Owner | " + ("Result |" if closed else "Next step |"))
        L.append("|---|---|---:|---|---|---|")
        for o in rows[: args.list_rows]:
            cd = to_date(o.get("CloseDate"))
            flag = " ⚠️" if (not closed and cd and cd < today) else ""
            last = ("Won ✅" if o.get("IsWon") else "Lost") if closed else sanitize(o.get("NextStep") or "—", 50)
            L.append(f"| {sanitize(o.get('Name'), 50)}{flag} | {sanitize(o.get('StageName'))} | "
                     f"{money(o.get('Amount') or 0)} | {o.get('CloseDate') or '—'} | "
                     f"{sanitize(soql_get(o, 'Owner.Name'))} | {last} |")
        if len(rows) > args.list_rows:
            L.append(f"\n_+{len(rows) - args.list_rows} more (raise --list-rows)._")
        L.append("")
    L.append(f"## Open opportunities ({len(open_opps)} · {money(open_val)})\n")
    if open_opps:
        opp_table(open_opps, False)
    else:
        L.append("_None open._\n")
    if closed_opps:
        L.append(f"## Closed in the last {args.days}d ({len(closed_opps)} · won {money(won_val)})\n")
        opp_table(closed_opps, True)

    # Cases.
    L.append(f"## Open cases ({len(cases)})\n")
    if cases:
        L.append("| Case | Priority | Status | Subject | Opened | Owner |")
        L.append("|---|---|---|---|---|---|")
        for c in cases[: args.list_rows]:
            esc = " 🔺" if c.get("IsEscalated") else ""
            L.append(f"| {c.get('CaseNumber') or c['Id']}{esc} | {sanitize(c.get('Priority') or '—')} | "
                     f"{sanitize(c.get('Status') or '—')} | {sanitize(c.get('Subject') or '—', 60)} | "
                     f"{ago(to_date(c.get('CreatedDate')), today)} | {sanitize(soql_get(c, 'Owner.Name'))} |")
        if len(cases) > args.list_rows:
            L.append(f"\n_+{len(cases) - args.list_rows} more (raise --list-rows)._")
        L.append("")
    else:
        L.append("_No open cases._\n")

    # Recent activity.
    L.append(f"## Recent activity (last {len(acts)})\n")
    if acts:
        L.append("| When | Kind | Subject | With | Rep | Notes |")
        L.append("|---|---|---|---|---|---|")
        for r in acts:
            L.append(f"| {r['_when'] or '—'} | {sanitize(r['_kind'])} | {sanitize(r.get('Subject') or '—', 60)} | "
                     f"{sanitize(soql_get(r, 'Who.Name'))} | {sanitize(soql_get(r, 'Owner.Name'))} | "
                     f"{sanitize(r.get('Description') or '', 140)} |")
        L.append("")
    else:
        L.append("_No logged Tasks or Events._\n")

    # Gong calls.
    if call_obj and gfm:
        L.append(f"## Recent Gong calls ({len(calls)})\n")
        L.append(f"_Object `{call_obj}` · linked via `{gfm['account'] or gfm['opp'] or '—'}`_\n")
        if calls:
            L.append("| When | Title | Length | Rep |")
            L.append("|---|---|---:|---|")
            for c in calls:
                v = c.get(gfm["dur"]) if gfm["dur"] else None
                mins = (v / 60.0 if gfm["dur_unit"] == "sec" else float(v)) \
                    if isinstance(v, (int, float)) else None
                when = to_date(c.get(gfm["when"])) if gfm["when"] else to_date(c.get("CreatedDate"))
                L.append(f"| {when or '—'} | {sanitize(c.get(gfm['title']) if gfm['title'] else '(untitled)', 80)} | "
                         f"{f'{mins:.0f}m' if mins is not None else '—'} | "
                         f"{sanitize(soql_get(c, 'Owner.Name')) if gfm['owner'] else '—'} |")
        else:
            L.append("_No Gong calls linked to this account._")
        L.append("")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Account brief — {html.escape(acct.get('Name') or aid)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")


if __name__ == "__main__":
    main()
