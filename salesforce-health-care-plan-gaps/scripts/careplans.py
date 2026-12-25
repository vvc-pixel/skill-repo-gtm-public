#!/usr/bin/env python3
"""Salesforce Health Cloud care-plan gaps — overdue care-plan work.

The "what's slipping on open care plans" check for care coordination. Detects
the care-plan model, then surfaces, worst first:

  1. Overdue high-priority work — open care-plan Tasks / CarePlanActivity past
     due at a high priority (drives --fail-exit).
  2. Missed follow-ups          — overdue items whose type marks a follow-up.
  3. Goals past target date     — GoalAssignment / CarePlanGoal__c not achieved.
  4. Stale care plans           — open plans with no task / activity / goal
     touched in --stale-days.
  5. Breakdowns by owner / care team / care program.

Models, detected in order (override with --model):
  new     CarePlan + CarePlanActivity + GoalAssignment (Integrated Care Mgmt),
          plus Tasks whose WhatId is a CarePlan.
  legacy  Case with a CarePlan record type (HealthCloudGA), Tasks on those Cases,
          and *CarePlanGoal__c goals.

PHI: patients appear only as salted pseudonyms (phi_guard.pseudonym), never by
name; plan/task/goal free text (Subject, Description, Name) is never selected.
Every select list goes through assert_safe_fields; breakdown counts go through
small_cell(). Patient rows show "days overdue", not calendar dates.

Read-only (describe + SOQL SELECTs). Standard library only. Auth via the `sf`
CLI or SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/careplans.py --target-org hc-prod
  python3 scripts/careplans.py --stale-days 21 --fail-exit
  python3 scripts/careplans.py --model legacy --high-priorities "High,Urgent"
"""

import argparse
import datetime as dt
from collections import defaultdict

from phi_guard import PHI_BANNER, assert_safe_fields, pseudonym, redact, small_cell
from sf_common import SF, parse_sf_dt, soql_get, in_list

CLOSED_WORDS = ["complet", "closed", "cancel", "inactive", "revok", "error", "ended",
                "terminat", "discharg", "achieved", "done", "declin", "withdrawn"]
DUE_WORDS = ["due", "target", "activitydate", "scheduled", "planned", "end"]
DATE_EXCLUDE = ["created", "lastmodified", "systemmodstamp", "birth", "lastactivity", "lastviewed",
                "lastreferenced", "start"]
PATIENT_WORDS = ["patient", "participant", "beneficiary", "member", "account"]
REF_EXCLUDE = ["owner", "createdby", "lastmodified", "recordtype", "template", "parent"]
CHUNK = 200


# --------------------------------------------------------------------------- #
# Describe helpers
# --------------------------------------------------------------------------- #
def describe(sf, sobject):
    try:
        d = sf.get_json(f"/services/data/v{sf.version}/sobjects/{sobject}/describe")
        return d if d.get("queryable", True) else None
    except Exception:
        return None


def global_sobjects(sf):
    try:
        return [s["name"] for s in sf.get_json(f"/services/data/v{sf.version}/sobjects/")
                .get("sobjects", [])]
    except Exception:
        return []


def _blob(f):
    return (f["name"] + " " + (f.get("label") or "")).lower()


def pick_field(fields, types, words, exclude=()):
    """Best field matching a type and any keyword, by keyword priority order."""
    cand = [f for f in fields if f.get("type") in types
            and not any(x in _blob(f) for x in exclude)]
    for w in words:
        for f in cand:
            if w in _blob(f):
                return f
    return None


def ref_to(fields, target, words=()):
    """A lookup whose referenceTo includes `target` (preferring keyword matches)."""
    cand = [f for f in fields if f.get("type") == "reference"
            and target in (f.get("referenceTo") or [])]
    for w in words:
        for f in cand:
            if w in _blob(f):
                return f
    return cand[0] if cand else None


def rel(f, leaf="Name"):
    return f"{f['relationshipName']}.{leaf}" if f and f.get("relationshipName") else None


class Obj:
    """Field map for one object: what we select and how we read it back."""

    def __init__(self, name, desc, parent_target=None, parent_words=()):
        fields = desc.get("fields", [])
        names = {f["name"] for f in fields}
        self.name = name
        self.status = "Status" if "Status" in names else \
            (pick_field(fields, {"picklist"}, ["status"]) or {}).get("name")
        self.due = pick_field(fields, {"date", "datetime"}, DUE_WORDS, DATE_EXCLUDE)
        self.priority = pick_field(fields, {"picklist", "string"}, ["priority"], ["description"])
        self.type = pick_field(fields, {"picklist"}, ["subtype", "type", "category"],
                               ["recordtype", "calltype"])
        self.owner = "OwnerId" if "OwnerId" in names else None
        self.parent = ref_to(fields, parent_target, parent_words) if parent_target else None
        self.patient = pick_field(fields, {"reference"}, PATIENT_WORDS, REF_EXCLUDE)
        self.program = pick_field(fields, {"reference"}, ["careprogram", "care program"])
        self.team = pick_field(fields, {"reference"}, ["careteam", "care team"])
        self.lad = "LastActivityDate" if "LastActivityDate" in names else None

    def select(self, extra=()):
        f = ["Id", "CreatedDate", "LastModifiedDate"]
        for x in (self.status, self.lad):
            if x:
                f.append(x)
        for x in (self.due, self.priority, self.type, self.parent, self.patient):
            if x:
                f.append(x["name"])
        if self.owner:
            f += ["OwnerId", "Owner.Name"]
        allow = []
        for x in (self.program, self.team):  # program / team names are not patient data
            if x and rel(x):
                f += [x["name"], rel(x)]
                allow.append(rel(x))
        f += list(extra)
        assert_safe_fields(f, extra_allow=allow)
        return f


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def parse_any(s):
    if not s:
        return None
    d = parse_sf_dt(s)
    if d:
        return d
    try:
        return dt.datetime.strptime(s[:10], "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def is_closed(status):
    s = (status or "").lower()
    return any(w in s for w in CLOSED_WORDS)


def is_queue(owner_id):
    return str(owner_id or "").startswith("00G")


def owner_label(r):
    if not r.get("OwnerId"):
        return None
    return f"{soql_get(r, 'Owner.Name')}{' (queue)' if is_queue(r.get('OwnerId')) else ''}"


def chunks(ids):
    for i in range(0, len(ids), CHUNK):
        yield ids[i:i + CHUNK]


def csv_set(s):
    return [x.strip().lower() for x in (s or "").split(",") if x.strip()]


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def record_type_ids(sf, sobject, word):
    try:
        rts = sf.soql(f"SELECT Id, DeveloperName FROM RecordType "
                      f"WHERE SobjectType = '{sobject}' AND IsActive = true")
    except Exception:
        return []
    return [r["Id"] for r in rts if word in (r.get("DeveloperName") or "").lower()]


# --------------------------------------------------------------------------- #
# Model detection + collection
# --------------------------------------------------------------------------- #
def detect_model(sf, want=None):
    for m in ([want] if want else ["new", "legacy"]):
        if m == "new":
            d = describe(sf, "CarePlan")
            if d:
                return {"model": "new", "plan_obj": "CarePlan", "plan": Obj("CarePlan", d),
                        "plan_where": ""}
        else:
            d = describe(sf, "Case")
            rt = record_type_ids(sf, "Case", "careplan") if d else []
            if d and rt:
                return {"model": "legacy", "plan_obj": "Case", "plan": Obj("Case", d),
                        "plan_where": f"RecordTypeId IN ({in_list(rt)}) AND IsClosed = false"}
    return None


def task_obj(sf):
    """Task field map with WhatId as the plan link (polymorphic, so set by hand)."""
    d = describe(sf, "Task")
    if not d:
        return None
    ob = Obj("Task", d)
    ob.parent = {"name": "WhatId", "relationshipName": None}
    ob.due = {"name": "ActivityDate", "type": "date"}
    ob.status = "Status"
    ob.patient = None  # resolved via the plan, not the task's WhoId
    ob.program = ob.team = None
    names = {f["name"] for f in d.get("fields", [])}
    ob.type = {"name": "TaskSubtype"} if "TaskSubtype" in names else \
        ({"name": "Type"} if "Type" in names else None)
    ob.extra = ["Type"] if ("Type" in names and ob.type and ob.type["name"] != "Type") else []
    ob.closed_field = "IsClosed"
    return ob


def main():
    ap = argparse.ArgumentParser(description="Health Cloud care-plan gaps (overdue care-plan work).")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--model", choices=["new", "legacy"],
                    help="Force the care-plan model instead of auto-detecting.")
    ap.add_argument("--stale-days", type=int, default=14,
                    help="Open plan with nothing touched in this many days is stale (default 14).")
    ap.add_argument("--high-priorities", default="high,urgent,critical",
                    help="Comma list of priority keywords counted as high (default high,urgent,critical).")
    ap.add_argument("--followup-types", default="follow",
                    help="Comma list of type keywords that mark a follow-up (default 'follow').")
    ap.add_argument("--where", default="", help="Extra SOQL filter ANDed into the care-plan query.")
    ap.add_argument("--list-rows", type=int, default=20, help="Rows per detail table (default 20).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if any high-priority item is overdue (alert-only schedulers).")
    args = ap.parse_args()
    high_w, fu_w = csv_set(args.high_priorities), csv_set(args.followup_types)

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(days=args.stale_days)

    L = [f"# Health Cloud care-plan gaps — {org_label}", "", PHI_BANNER, ""]

    m = detect_model(sf, args.model)
    if not m:
        L.append("_No care-plan model found: checked CarePlan (Integrated Care Management) and "
                 "Case with a CarePlan record type (legacy HealthCloudGA). Pass --model to force one._")
        report = "\n".join(L)
        print(report)
        if args.out:
            open(args.out, "w").write(report)
        return

    # ---- Plans --------------------------------------------------------------- #
    pob = m["plan"]
    where = [w for w in (m["plan_where"], f"({args.where})" if args.where else "") if w]
    # Legacy plans are Cases: CaseNumber lets an authorized user open the record.
    extra = ["CaseNumber"] if m["plan_obj"] == "Case" else []
    plans = sf.soql(f"SELECT {', '.join(pob.select(extra))} FROM {m['plan_obj']}"
                    + (f" WHERE {' AND '.join(where)}" if where else ""))
    if m["model"] == "new" and pob.status:
        plans = [p for p in plans if not is_closed(p.get(pob.status))]
    plan_by_id = {p["Id"]: p for p in plans}
    plan_ids = list(plan_by_id)

    def plan_ctx(pid):
        """(patient pseudonym, owner, program, team) for a plan id."""
        p = plan_by_id.get(pid, {})
        pat = p.get(pob.patient["name"]) if pob.patient else None
        return (pseudonym(pat or pid), owner_label(p) or "—",
                sanitize(soql_get(p, rel(pob.program)), 40) if pob.program else "—",
                # Care teams are per patient and often named after them
                # ("Jane Doe Care Team"), so scrub the name before printing.
                sanitize(redact(soql_get(p, rel(pob.team))), 40) if pob.team else "—")

    def case_no(pid):
        return plan_by_id.get(pid, {}).get("CaseNumber") or "—"

    last_touch = {}

    def touch(pid, when):
        if pid in plan_by_id and when and (pid not in last_touch or when > last_touch[pid]):
            last_touch[pid] = when

    # ---- Work items: Tasks on plans + CarePlanActivity (new model) ------------ #
    items = []  # dicts: kind, plan, due, priority, type, owner
    tob = task_obj(sf)
    sources = []
    if tob:
        sources.append(("Task", tob))
    if m["model"] == "new":
        d = describe(sf, "CarePlanActivity")
        if d:
            sources.append(("CarePlanActivity", Obj("CarePlanActivity", d, "CarePlan", ("careplan",))))
    detected = []
    for sobj, ob in sources:
        if not ob.parent:
            continue
        detected.append(sobj)
        flds = ob.select(getattr(ob, "extra", []) + (["IsClosed"] if sobj == "Task" else []))
        for chunk in chunks(plan_ids):
            q = f"SELECT {', '.join(flds)} FROM {sobj} WHERE {ob.parent['name']} IN ({in_list(chunk)})"
            if sobj == "Task":
                q += f" AND (IsClosed = false OR LastModifiedDate >= {sf.soql_lit(cutoff)})"
            for r in sf.soql(q):
                pid = r.get(ob.parent["name"])
                touch(pid, parse_any(r.get("LastModifiedDate")))
                closed = r.get("IsClosed") if sobj == "Task" else is_closed(r.get(ob.status))
                due = parse_any(r.get(ob.due["name"])) if ob.due else None
                if closed or not due or due.date() >= now.date():
                    continue
                typ = " ".join(str(r.get(x)) for x in
                               ([ob.type["name"]] if ob.type else []) + getattr(ob, "extra", [])
                               if r.get(x))
                items.append({"kind": "Task" if sobj == "Task" else "Activity", "plan": pid,
                              "days": (now.date() - due.date()).days,
                              "priority": r.get(ob.priority["name"]) if ob.priority else None,
                              "type": typ, "owner": owner_label(r)})

    # ---- Goals --------------------------------------------------------------- #
    goals = []
    goal_obj = None
    if m["model"] == "new":
        gname = "GoalAssignment"
        d = describe(sf, gname)
        gob = Obj(gname, d, "CarePlan", ("careplan",)) if d else None
    else:
        gname = next((n for n in global_sobjects(sf) if n.lower().endswith("careplangoal__c")), None)
        d = describe(sf, gname) if gname else None
        gob = Obj(gname, d, "Case", ("careplan",)) if d else None
    if gob and gob.parent and gob.due:
        goal_obj = gname
        for chunk in chunks(plan_ids):
            for r in sf.soql(f"SELECT {', '.join(gob.select())} FROM {gname} "
                             f"WHERE {gob.parent['name']} IN ({in_list(chunk)})"):
                pid = r.get(gob.parent["name"])
                touch(pid, parse_any(r.get("LastModifiedDate")))
                due = parse_any(r.get(gob.due["name"]))
                if is_closed(r.get(gob.status)) or not due or due.date() >= now.date():
                    continue
                goals.append({"kind": "Goal", "plan": pid, "days": (now.date() - due.date()).days,
                              "priority": r.get(gob.priority["name"]) if gob.priority else None,
                              "type": "", "owner": owner_label(r)})

    # ---- Stale plans ---------------------------------------------------------- #
    stale = []
    for pid, p in plan_by_id.items():
        if pob.lad:
            touch(pid, parse_any(p.get(pob.lad)))
        last = last_touch.get(pid) or parse_any(p.get("CreatedDate"))
        if last and last < cutoff:
            stale.append({"plan": pid, "days": (now - last).days})

    def is_high(x):
        return any(w in str(x.get("priority") or "").lower() for w in high_w)

    high = [x for x in items + goals if is_high(x)]
    followups = [x for x in items if fu_w and any(w in x["type"].lower() for w in fu_w)]
    has_type = any(x["type"] for x in items)

    model_label = {"new": "CarePlan / CarePlanActivity / GoalAssignment",
                   "legacy": "Case (CarePlan record type) + Tasks (HealthCloudGA)"}[m["model"]]
    L.append(f"_Generated {now:%Y-%m-%d %H:%M UTC} · API v{sf.version} · model: **{model_label}** · "
             f"{len(plans)} open care plan(s) · work items from {', '.join(detected) or 'none'} · "
             f"goals from {goal_obj or 'none found'} · stale = {args.stale_days}d_\n")
    banner = "⚠️  Needs attention" if high else ("🟠  Gaps found" if (items or goals or stale)
                                                 else "✅  All clear")
    L.append(f"**{banner}** — {len(high)} high-priority overdue, {len(items)} overdue task(s)/"
             f"activit(ies), {len(followups)} missed follow-up(s), {len(goals)} goal(s) past target, "
             f"{len(stale)} stale plan(s).\n")

    def item_table(rows, title):
        L.append(title)
        L.append("| Patient | Case # | Item | Days overdue | Priority | Type | Owner | Program |")
        L.append("|---|---|---|---:|---|---|---|---|")
        for x in sorted(rows, key=lambda x: -x["days"])[: args.list_rows]:
            pat, powner, prog, _team = plan_ctx(x["plan"])
            L.append(f"| {pat} | {case_no(x['plan'])} | {x['kind']} | {x['days']} | {sanitize(x['priority'] or '—')} "
                     f"| {sanitize(x['type'] or '—', 30)} | {sanitize(x['owner'] or powner)} | {prog} |")
        if len(rows) > args.list_rows:
            L.append(f"\n_+{len(rows) - args.list_rows} more._")
        L.append("")

    if high:
        item_table(high, f"## 🔴 High-priority overdue ({len(high)})\n")
    if followups:
        item_table(followups, f"## 📞 Missed follow-ups ({len(followups)})\n")
    elif items and not has_type:
        L.append("_Work items carry no type/subtype values, so follow-ups can't be told apart from "
                 "other tasks._\n")
    if goals:
        item_table(goals, f"## 🎯 Goals past target date ({len(goals)})\n")
    elif not goal_obj:
        L.append("_No goal object with a care-plan link and a target date was found — goals "
                 "skipped._\n")
    if stale:
        L.append(f"## 💤 Stale care plans — nothing touched in {args.stale_days}+ days ({len(stale)})\n")
        L.append("| Patient | Case # | Days since last touch | Owner | Program | Care team |")
        L.append("|---|---|---:|---|---|---|")
        for s in sorted(stale, key=lambda s: -s["days"])[: args.list_rows]:
            pat, powner, prog, team = plan_ctx(s["plan"])
            L.append(f"| {pat} | {case_no(s['plan'])} | {s['days']} | {sanitize(powner)} | {prog} | {team} |")
        if len(stale) > args.list_rows:
            L.append(f"\n_+{len(stale) - args.list_rows} more._")
        L.append("")

    # ---- Breakdowns ----------------------------------------------------------- #
    def breakdown(title, key_fn):
        agg = defaultdict(lambda: [0, 0, 0, 0, 0])  # plans, overdue, high, goals, stale
        for pid in plan_ids:
            agg[key_fn(pid, None)][0] += 1
        for x in items:
            agg[key_fn(x["plan"], x)][1] += 1
        for x in high:
            agg[key_fn(x["plan"], x)][2] += 1
        for x in goals:
            agg[key_fn(x["plan"], x)][3] += 1
        for s in stale:
            agg[key_fn(s["plan"], None)][4] += 1
        if not agg or list(agg) == ["—"]:
            return
        L.append(title)
        L.append("| | Open plans | Overdue items | High-pri overdue | Goals past target | Stale plans |")
        L.append("|---|---:|---:|---:|---:|---:|")
        rows = sorted(agg.items(), key=lambda kv: (-kv[1][2], -kv[1][1], -kv[1][4]))
        for k, v in rows[: args.list_rows]:
            L.append(f"| {sanitize(k)} | " + " | ".join(small_cell(n) for n in v) + " |")
        if len(rows) > args.list_rows:
            L.append(f"\n_+{len(rows) - args.list_rows} more._")
        L.append("")

    if plans:
        breakdown("## By owner / queue\n",
                  lambda pid, x: (x or {}).get("owner") or plan_ctx(pid)[1])
        if pob.team:
            breakdown("## By care team\n", lambda pid, x: plan_ctx(pid)[3])
        if pob.program:
            breakdown("## By care program\n", lambda pid, x: plan_ctx(pid)[2])
        L.append("_Breakdown counts below the minimum cell size show as `<N` "
                 "(PHI_GUARD_MIN_CELL)._\n")
    else:
        L.append("_No open care plans in scope._\n")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Care-plan gaps — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and high:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
