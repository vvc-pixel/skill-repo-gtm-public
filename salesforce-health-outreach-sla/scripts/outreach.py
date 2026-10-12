#!/usr/bin/env python3
"""Salesforce Health Cloud patient outreach SLA — intake not contacted in time.

The "who's waiting for a call back" check for patient access / intake teams.
Looks at intake and referral Cases/Leads (by record type) created in the last
--days and measures time from creation to first outbound contact:

  * first Task of type Call/Email (outbound — inbound calls don't count),
  * first Event of those types,
  * first outbound EmailMessage (Cases), or
  * first Status change off a "new" status (CaseHistory / LeadHistory),

whichever comes first. Then surfaces, worst first:

  1. Open breaches        — not contacted and older than --sla-hours.
  2. At risk              — not contacted, past --at-risk-pct of the SLA.
  3. Unassigned in queue  — not contacted and still owned by a queue.
  4. Contacted late       — first contact came after the SLA.
  5. Aging buckets, time-to-first-contact distribution, by queue/owner and
     record type.

Built on the salesforce-support-sla-monitor approach (queue = 00G owner prefix,
wall-clock age from CreatedDate, 200-id IN chunks).

PHI: patients appear only as salted pseudonyms; no name/contact/free-text
field is selected (every select list goes through assert_safe_fields), patient
rows show ages rather than dates, and breakdown counts go through small_cell().

Read-only (describe + SOQL SELECTs). Standard library only. Auth via the `sf`
CLI or SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/outreach.py --target-org hc-prod
  python3 scripts/outreach.py --sla-hours 4 --record-types "Patient_Intake,Referral"
  python3 scripts/outreach.py --objects Lead --days 7 --fail-exit
"""

import argparse
import datetime as dt
from collections import defaultdict

from phi_guard import PHI_BANNER, assert_safe_fields, pseudonym, small_cell
from sf_common import SF, parse_sf_dt, soql_get, in_list

# Age buckets in hours; label + lower bound (ascending).
BUCKETS = [("< 4h", 0), ("4–24h", 4), ("1–3d", 24), ("3–7d", 72), ("> 7d", 168)]
CHUNK = 200
BASE_FIELDS = {
    "Case": ["Id", "CaseNumber", "Status", "Priority", "Origin", "CreatedDate", "IsClosed",
             "OwnerId", "Owner.Name", "RecordTypeId", "RecordType.Name"],
    "Lead": ["Id", "Status", "LeadSource", "CreatedDate", "IsConverted",
             "OwnerId", "Owner.Name", "RecordTypeId", "RecordType.Name"],
}
# Which activity field links back to the record (Cases via WhatId, Leads via WhoId).
LINK = {"Case": "WhatId", "Lead": "WhoId"}
HISTORY = {"Case": ("CaseHistory", "CaseId"), "Lead": ("LeadHistory", "LeadId")}


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def describe_names(sf, sobject):
    try:
        d = sf.get_json(f"/services/data/v{sf.version}/sobjects/{sobject}/describe")
        return {f["name"] for f in d.get("fields", [])} if d.get("queryable", True) else set()
    except Exception:
        return set()


def hours_between(a, b):
    return (b - a).total_seconds() / 3600.0


def is_queue(owner_id):
    return str(owner_id or "").startswith("00G")


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def bucket_label(h):
    lbl = BUCKETS[0][0]
    for name, lo in BUCKETS:
        if h >= lo:
            lbl = name
    return lbl


def fmt_age(h):
    return f"{h/24:.1f}d" if h >= 24 else f"{h:.0f}h"


def chunks(ids):
    for i in range(0, len(ids), CHUNK):
        yield ids[i:i + CHUNK]


def csv_list(s):
    return [x.strip() for x in (s or "").split(",") if x.strip()]


def owner_label(r):
    return f"{soql_get(r, 'Owner.Name')}{' (queue)' if is_queue(r.get('OwnerId')) else ''}"


def median(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else None


def safe_soql(sf, fields, rest):
    """Every query in this script goes through the PHI guard first."""
    assert_safe_fields(fields)
    return sf.soql(f"SELECT {', '.join(fields)} {rest}")


# --------------------------------------------------------------------------- #
# Collection
# --------------------------------------------------------------------------- #
def matching_record_types(sf, sobject, patterns):
    """Active record type ids on `sobject` whose DeveloperName matches any pattern."""
    try:
        rts = safe_soql(sf, ["Id", "DeveloperName"],
                        f"FROM RecordType WHERE SobjectType = '{sobject}' AND IsActive = true")
    except Exception:
        return []
    if patterns == ["*"]:
        return [r["Id"] for r in rts]
    pats = [p.lower().replace(" ", "_") for p in patterns]
    return [r["Id"] for r in rts
            if any(p in (r.get("DeveloperName") or "").lower() for p in pats)]


def first_contacts(sf, sobject, ids, contact_types, new_statuses, channels):
    """Return {record_id: (first_contact_dt, channel)} across all contact sources."""
    first = {}

    def hit(rid, when, channel):
        if rid and when and (rid not in first or when < first[rid][0]):
            first[rid] = (when, channel)

    link = LINK[sobject]
    types = in_list(contact_types)
    task_names = describe_names(sf, "Task")
    for chunk in chunks(ids):
        ids_in = in_list(chunk)
        # Tasks (Call/Email), excluding inbound calls.
        if task_names:
            tf = [link, "CreatedDate", "Type"]
            cond = f"Type IN ({types})"
            if "TaskSubtype" in task_names:
                tf.append("TaskSubtype")
                cond = f"({cond} OR TaskSubtype IN ({types}))"
            if "CallType" in task_names:
                tf.append("CallType")
            try:
                for t in safe_soql(sf, tf, f"FROM Task WHERE {link} IN ({ids_in}) AND {cond}"):
                    if (t.get("CallType") or "").lower() == "inbound":
                        continue
                    hit(t.get(link), parse_sf_dt(t.get("CreatedDate")), "task")
                channels.add("Task")
            except Exception:
                pass
        # Events of the same types.
        try:
            for e in safe_soql(sf, [link, "CreatedDate", "Type"],
                               f"FROM Event WHERE {link} IN ({ids_in}) AND Type IN ({types})"):
                hit(e.get(link), parse_sf_dt(e.get("CreatedDate")), "event")
            channels.add("Event")
        except Exception:
            pass
        # Outbound email on Cases.
        if sobject == "Case":
            try:
                for em in safe_soql(sf, ["ParentId", "MessageDate", "CreatedDate"],
                                    f"FROM EmailMessage WHERE Incoming = false "
                                    f"AND ParentId IN ({ids_in})"):
                    hit(em.get("ParentId"),
                        parse_sf_dt(em.get("MessageDate") or em.get("CreatedDate")), "email")
                channels.add("EmailMessage")
            except Exception:
                pass
        # First status change off a "new" status (needs field history on Status).
        hobj, hkey = HISTORY[sobject]
        try:
            for h in safe_soql(sf, [hkey, "CreatedDate", "OldValue", "NewValue"],
                               f"FROM {hobj} WHERE Field = 'Status' AND {hkey} IN ({ids_in})"):
                old = str(h.get("OldValue") or "").lower()
                new = str(h.get("NewValue") or "").lower()
                if old in new_statuses and new not in new_statuses:
                    hit(h.get(hkey), parse_sf_dt(h.get("CreatedDate")), "status")
            channels.add(hobj)
        except Exception:
            pass
    return first


def main():
    ap = argparse.ArgumentParser(description="Health Cloud patient outreach / intake SLA monitor.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--days", type=int, default=14,
                    help="Look at intake records created in the last N days (default 14).")
    ap.add_argument("--sla-hours", type=float, default=24.0,
                    help="First outbound contact is due within this many hours (default 24).")
    ap.add_argument("--at-risk-pct", type=float, default=75.0,
                    help="Uncontacted records past this %% of the SLA are 'at risk' (default 75).")
    ap.add_argument("--objects", default="Case,Lead", help="Objects to check (default Case,Lead).")
    ap.add_argument("--record-types", default="intake,referral",
                    help="Comma list of record-type DeveloperName fragments (default "
                         "'intake,referral'; '*' = all record types).")
    ap.add_argument("--contact-types", default="Call,Email",
                    help="Task/Event Type (or TaskSubtype) values counted as outreach (default Call,Email).")
    ap.add_argument("--new-statuses", default="New",
                    help="Comma list of statuses meaning 'not yet contacted' (default New).")
    ap.add_argument("--where", default="", help="Extra SOQL filter ANDed into each record query.")
    ap.add_argument("--list-rows", type=int, default=20, help="Rows per detail table (default 20).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero on any SLA breach in the window (alert-only schedulers).")
    args = ap.parse_args()
    patterns = csv_list(args.record_types) or ["*"]
    contact_types = csv_list(args.contact_types)
    new_statuses = {s.lower() for s in csv_list(args.new_statuses)}
    sla = args.sla_hours

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    now = dt.datetime.now(dt.timezone.utc)
    since = now - dt.timedelta(days=args.days)

    # ---- Records -------------------------------------------------------------- #
    recs, scope_notes, channels = [], [], set()
    for sobject in csv_list(args.objects):
        if sobject not in BASE_FIELDS:
            scope_notes.append(f"{sobject}: unsupported (Case or Lead only)")
            continue
        names = describe_names(sf, sobject)
        if not names:
            scope_notes.append(f"{sobject}: not queryable")
            continue
        rt_ids = matching_record_types(sf, sobject, patterns)
        if not rt_ids:
            scope_notes.append(f"{sobject}: no record type matching {', '.join(patterns)}")
            continue
        fields = [f for f in BASE_FIELDS[sobject] if f.split(".")[0] in names or "." in f]
        where = f"CreatedDate >= {sf.soql_lit(since)} AND RecordTypeId IN ({in_list(rt_ids)})"
        if args.where:
            where += f" AND ({args.where})"
        rows = safe_soql(sf, fields, f"FROM {sobject} WHERE {where} ORDER BY CreatedDate ASC")
        first = first_contacts(sf, sobject, [r["Id"] for r in rows], contact_types,
                               new_statuses, channels)
        for r in rows:
            r["_obj"] = sobject
            r["_first"] = first.get(r["Id"])
        recs.extend(rows)
        scope_notes.append(f"{sobject}: {len(rows)} record(s) across {len(rt_ids)} record type(s)")

    # ---- Classify ------------------------------------------------------------- #
    for r in recs:
        created = parse_sf_dt(r.get("CreatedDate")) or now
        r["_age"] = hours_between(created, now)
        closed = bool(r.get("IsClosed") or r.get("IsConverted"))
        status = (r.get("Status") or "").lower()
        if r["_first"]:
            ttc = max(0.0, hours_between(created, r["_first"][0]))
            r["_ttc"] = ttc
            r["_state"] = "on_time" if ttc <= sla else "late"
        elif status and status not in new_statuses:
            # Status moved on but we can't see when (no history / no activity).
            r["_state"] = "unknown"
        elif closed:
            r["_state"] = "closed_no_contact"
        elif r["_age"] > sla:
            r["_state"] = "breach_open"
        else:
            r["_state"] = "pending"

    by_state = defaultdict(list)
    for r in recs:
        by_state[r["_state"]].append(r)
    open_breach = by_state["breach_open"]
    late = by_state["late"]
    at_risk = [r for r in by_state["pending"] if r["_age"] >= sla * args.at_risk_pct / 100]
    waiting = open_breach + by_state["pending"]
    unassigned = [r for r in waiting if is_queue(r.get("OwnerId"))]
    breaches = len(open_breach) + len(late)
    ttcs = [r["_ttc"] for r in recs if "_ttc" in r]

    L = [f"# Health Cloud patient outreach SLA — {org_label}", "", PHI_BANNER, "",
         f"_Generated {now:%Y-%m-%d %H:%M UTC} · API v{sf.version} · {len(recs)} intake record(s) "
         f"created in the last {args.days}d · SLA {sla:g}h to first outbound contact_",
         f"_Scope: {'; '.join(scope_notes) or 'nothing in scope'} · contact sources read: "
         f"{', '.join(sorted(channels)) or 'none'}_\n"]
    banner = "⚠️  Needs attention" if breaches else "✅  All clear"
    L.append(f"**{banner}** — {len(open_breach)} open breach(es) awaiting contact, {len(late)} "
             f"contacted late, {len(at_risk)} at risk, {len(unassigned)} uncontacted in a queue.\n")

    def rec_table(rows, title, age_label="Age"):
        L.append(title)
        # Case # lets an authorized user open the record; it isn't patient-identifying.
        L.append(f"| Patient | Case # | Object | Record type | Status | Owner / queue | {age_label} |")
        L.append("|---|---|---|---|---|---|---:|")
        for r in rows[: args.list_rows]:
            age = fmt_age(r["_ttc"]) if age_label != "Age" else fmt_age(r["_age"])
            L.append(f"| {pseudonym(r['Id'])} | {r.get('CaseNumber') or '—'} | {r['_obj']} | {sanitize(soql_get(r, 'RecordType.Name'))} "
                     f"| {sanitize(r.get('Status') or '—')} | {sanitize(owner_label(r))} | {age} |")
        if len(rows) > args.list_rows:
            L.append(f"\n_+{len(rows) - args.list_rows} more._")
        L.append("")

    if open_breach:
        rec_table(sorted(open_breach, key=lambda r: -r["_age"]),
                  f"## ⚠️ Not contacted, past {sla:g}h SLA ({len(open_breach)})\n")
    if at_risk:
        rec_table(sorted(at_risk, key=lambda r: -r["_age"]),
                  f"## ⏳ At risk — past {args.at_risk_pct:g}% of SLA, not contacted ({len(at_risk)})\n")
    if unassigned:
        rec_table(sorted(unassigned, key=lambda r: -r["_age"]),
                  f"## 📥 Uncontacted & unassigned in a queue ({len(unassigned)})\n")
    if late:
        rec_table(sorted(late, key=lambda r: -r["_ttc"]),
                  f"## 🐢 Contacted late ({len(late)})\n", age_label="Time to contact")

    # Time-to-first-contact distribution.
    if recs:
        L.append("## Time to first contact\n")
        if len(ttcs) and small_cell(len(ttcs)) == str(len(ttcs)):
            ttcs.sort()
            p90 = ttcs[min(len(ttcs) - 1, int(len(ttcs) * 0.9))]
            within = sum(1 for t in ttcs if t <= sla)
            L.append(f"{len(ttcs)} contacted · median **{fmt_age(median(ttcs))}** · p90 {fmt_age(p90)} · "
                     f"**{within/len(ttcs)*100:.0f}%** within SLA.\n")
        else:
            L.append(f"_{small_cell(len(ttcs))} contacted record(s) — too few for a distribution._\n")
        ch = defaultdict(int)
        for r in recs:
            if r["_first"]:
                ch[r["_first"][1]] += 1
        if ch:
            label = {"task": "Task (call/email)", "event": "Event", "email": "Outbound email",
                     "status": "Status change off new"}
            L.append("| First contact via | Records |")
            L.append("|---|---:|")
            for k, n in sorted(ch.items(), key=lambda x: -x[1]):
                L.append(f"| {label.get(k, k)} | {small_cell(n)} |")
            L.append("")
        other = [(k, len(by_state[k])) for k in ("unknown", "closed_no_contact") if by_state[k]]
        for k, n in other:
            L.append({"unknown": f"_{small_cell(n)} record(s) moved off a new status with no visible "
                                 f"history/activity — contact time unknown, not counted as breaches._",
                      "closed_no_contact": f"_{small_cell(n)} record(s) closed/converted with no "
                                           f"outbound contact logged._"}[k])
        if other:
            L.append("")

    # Aging buckets for records still waiting.
    if waiting:
        counts = {name: 0 for name, _ in BUCKETS}
        for r in waiting:
            counts[bucket_label(r["_age"])] += 1
        mx = max(counts.values()) or 1
        L.append("## Waiting for first contact, by age\n")
        L.append("| Age | Records | |")
        L.append("|---|---:|---|")
        for name, _lo in BUCKETS:
            n = counts[name]
            cell = small_cell(n)
            bar = "█" * round(20 * n / mx) if cell == str(n) else ""  # no bar for suppressed cells
            L.append(f"| {name} | {cell} | {bar} |")
        L.append("")

    # By queue/owner and record type.
    def breakdown(title, key_fn):
        agg = defaultdict(lambda: {"n": 0, "on_time": 0, "late": 0, "breach_open": 0,
                                   "pending": 0, "ttc": []})
        for r in recs:
            a = agg[key_fn(r)]
            a["n"] += 1
            if r["_state"] in a:
                a[r["_state"]] += 1
            if "_ttc" in r:
                a["ttc"].append(r["_ttc"])
        L.append(title)
        L.append("| | Records | On time | Late | Open breaches | Waiting | Median to contact |")
        L.append("|---|---:|---:|---:|---:|---:|---:|")
        rows = sorted(agg.items(), key=lambda kv: (-kv[1]["breach_open"], -kv[1]["late"], -kv[1]["n"]))
        for k, a in rows[: args.list_rows]:
            # Suppress the median when it rests on fewer records than the min cell.
            med = fmt_age(median(a["ttc"])) if a["ttc"] and \
                small_cell(len(a["ttc"])) == str(len(a["ttc"])) else "—"
            L.append(f"| {sanitize(k)} | {small_cell(a['n'])} | {small_cell(a['on_time'])} "
                     f"| {small_cell(a['late'])} | {small_cell(a['breach_open'])} "
                     f"| {small_cell(a['pending'])} | {med} |")
        if len(rows) > args.list_rows:
            L.append(f"\n_+{len(rows) - args.list_rows} more._")
        L.append("")

    if recs:
        breakdown("## By queue / owner\n", owner_label)
        breakdown("## By record type\n",
                  lambda r: f"{r['_obj']} · {soql_get(r, 'RecordType.Name')}")
    else:
        L.append("_No intake records in scope for the window._\n")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Outreach SLA — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and breaches:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
