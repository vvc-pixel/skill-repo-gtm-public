#!/usr/bin/env python3
"""Salesforce Health Cloud referral leakage — which referring providers went quiet.

Counts inbound patient referrals per referring provider/facility in rolling
7-day weeks over --weeks (default 12) and surfaces, worst first:

  1. Went to zero      — providers with a real baseline and no referrals in the
     last 4 weeks.
  2. Dropped           — last-4-week weekly rate down more than --drop-pct vs
     the provider's prior weekly average.
  3. New referrers     — providers sending referrals now who sent none before.
  4. Status funnel     — received → scheduled → completed (+ declined/cancelled).
  5. Referral → first appointment lag, when an appointment date field exists.

The referral model is detected, in order:
  a. ClinicalServiceRequest (Health Cloud standard referral object) — referrer
     via RequesterId / a Referring* lookup found by describe.
  b. Lead with a Referral record type (Health Cloud's patient-referral Lead
     pattern) — referrer via a Referring* lookup found by describe.
  c. A custom *Referral__c object.

PHI: referring providers/facilities (business entities / HCPs) are named;
patients never are. Every select list goes through phi_guard.assert_safe_fields,
the patient lookup is never selected, and per-provider counts go through
small_cell(). See phi_guard.py.

Read-only (describe + SOQL SELECTs). Standard library only. Auth via the `sf`
CLI or SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/referrals.py --target-org hc-prod
  python3 scripts/referrals.py --weeks 16 --drop-pct 40
  python3 scripts/referrals.py --model lead --referrer-field HealthCloudGA__ReferringPractitioner__c
"""

import argparse
import datetime as dt
from collections import defaultdict

from phi_guard import PHI_BANNER, assert_safe_fields, small_cell
from sf_common import SF, parse_sf_dt, soql_get

RECENT_WEEKS = 4  # "last 4 weeks" comparison window
SPARK = "▁▂▃▄▅▆▇█"

# Referrer lookups, by priority. Matched against field name + label (lowercased).
REFERRER_WORDS = ["referringprovider", "referring provider", "referringpractitioner",
                  "referring practitioner", "referringfacility", "referringorganization",
                  "referring organization", "referring", "referrer", "referredby",
                  "referred by", "requester"]
# Never treat these as the referrer (receiving side, patient, audit fields).
REFERRER_EXCLUDE = ["patient", "referredto", "referred to", "receiving", "performer",
                    "owner", "createdby", "lastmodified", "recordtype", "account owner"]
APPT_WORDS = ["firstappointment", "first appointment", "appointment", "scheduleddate",
              "scheduled date", "scheduled", "occurrence"]
APPT_EXCLUDE = ["created", "lastmodified", "systemmodstamp", "birth", "lastactivity"]

# Status → funnel stage keyword defaults (case-insensitive substring match).
SCHEDULED_WORDS = ["schedul", "booked", "appointment", "accepted", "in progress"]
COMPLETED_WORDS = ["complet", "fulfill", "seen", "convert", "closed - won", "done"]
LOST_WORDS = ["cancel", "declin", "reject", "revok", "denied", "closed - lost",
              "not converted", "error", "unqualified", "expired"]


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
    for w in words:  # earlier keywords win
        for f in cand:
            if w in _blob(f):
                return f
    return None


def referrer_candidates(fields):
    """All plausible referrer lookups (for the 'also available' hint)."""
    return [f for f in fields if f.get("type") == "reference"
            and any(w in _blob(f) for w in REFERRER_WORDS)
            and not any(x in _blob(f) for x in REFERRER_EXCLUDE)]


def field_by_name(fields, name):
    return next((f for f in fields if f["name"].lower() == (name or "").lower()), None)


# --------------------------------------------------------------------------- #
# Model detection
# --------------------------------------------------------------------------- #
def referral_record_type_ids(sf, sobject="Lead"):
    """Active record types on `sobject` whose DeveloperName mentions 'referral'."""
    try:
        rts = sf.soql(f"SELECT Id, DeveloperName FROM RecordType "
                      f"WHERE SobjectType = '{sobject}' AND IsActive = true")
    except Exception:
        return []
    return [r["Id"] for r in rts if "referral" in (r.get("DeveloperName") or "").lower()]


def detect_model(sf, want=None, custom_object=None, referrer_field=None):
    """Return a dict describing the referral model, or None if nothing usable."""
    order = [want] if want else ["csr", "lead", "custom"]
    for m in order:
        if m == "csr":
            d = describe(sf, "ClinicalServiceRequest")
            if not d:
                continue
            rt_where = ""
        elif m == "lead":
            d = describe(sf, "Lead")
            rt_ids = referral_record_type_ids(sf, "Lead") if d else []
            if not d or not rt_ids:
                continue
            rt_where = "RecordTypeId IN (" + ", ".join(f"'{i}'" for i in rt_ids) + ")"
        else:
            names = [custom_object] if custom_object else \
                [n for n in global_sobjects(sf) if n.lower().endswith("referral__c")]
            d = None
            for n in names:
                d = describe(sf, n)
                if d:
                    break
            if not d:
                continue
            rt_where = ""
        fields = d.get("fields", [])
        ref = field_by_name(fields, referrer_field) if referrer_field else \
            pick_field(fields, {"reference"}, REFERRER_WORDS, REFERRER_EXCLUDE)
        if not ref or not ref.get("relationshipName"):
            continue  # object exists but no referrer lookup — try the next model
        names = {f["name"] for f in fields}
        appt = pick_field(fields, {"date", "datetime"}, APPT_WORDS, APPT_EXCLUDE)
        return {
            "model": m,
            "object": d.get("name"),
            "referrer": ref,
            "others": [f["name"] for f in referrer_candidates(fields) if f["name"] != ref["name"]],
            "appt": appt,
            "status": "Status" if "Status" in names else None,
            "converted": "IsConverted" if (m == "lead" and "IsConverted" in names) else None,
            "rt_where": rt_where,
            "fields": fields,
        }
    return None


# --------------------------------------------------------------------------- #
# Analysis
# --------------------------------------------------------------------------- #
def parse_any(s):
    """Salesforce datetime or date string → aware UTC datetime."""
    if not s:
        return None
    d = parse_sf_dt(s)
    if d:
        return d
    try:
        return dt.datetime.strptime(s[:10], "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def stage_of(status, converted, sched_words, comp_words):
    s = (status or "").lower()
    if converted:
        return "completed"
    # Lost before completed so "Closed - Not Converted" doesn't read as completed.
    if any(w in s for w in LOST_WORDS):
        return "lost"
    if any(w in s for w in comp_words):
        return "completed"
    if any(w in s for w in sched_words):
        return "scheduled"
    return "received"


def spark(counts):
    """Relative shape only (oldest → newest); no absolute counts."""
    mx = max(counts) or 1
    return "".join(SPARK[min(7, round(7 * c / mx))] if c else "·" for c in counts)


def pct_change(recent_avg, prior_avg):
    return (recent_avg - prior_avg) / prior_avg * 100 if prior_avg else None


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def csv_set(s, default):
    return [x.strip().lower() for x in s.split(",") if x.strip()] if s else default


def main():
    ap = argparse.ArgumentParser(description="Health Cloud referral leakage by referring provider.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--weeks", type=int, default=12,
                    help="Rolling 7-day weeks to analyse (default 12; min 6). Last 4 vs the rest.")
    ap.add_argument("--drop-pct", type=float, default=50.0,
                    help="Flag providers whose last-4-week weekly rate fell more than this %% "
                         "vs their prior weekly average (default 50).")
    ap.add_argument("--min-prior", type=int, default=4,
                    help="Minimum referrals in the prior window for drop/zero flags (default 4).")
    ap.add_argument("--model", choices=["csr", "lead", "custom"],
                    help="Force the referral model instead of auto-detecting.")
    ap.add_argument("--object", help="Custom referral object API name (with --model custom).")
    ap.add_argument("--referrer-field", help="Referrer lookup API name (default: detected by describe).")
    ap.add_argument("--appointment-field", help="First-appointment date field (default: detected).")
    ap.add_argument("--date-field", default="CreatedDate",
                    help="Field that dates a referral (default CreatedDate).")
    ap.add_argument("--scheduled-statuses", help="Comma list of status keywords meaning 'scheduled'.")
    ap.add_argument("--completed-statuses", help="Comma list of status keywords meaning 'completed'.")
    ap.add_argument("--where", default="", help="Extra SOQL filter ANDed in, e.g. \"Type='Referral'\".")
    ap.add_argument("--list-rows", type=int, default=20, help="Rows per detail table (default 20).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if any provider dropped or went to zero (alert-only schedulers).")
    args = ap.parse_args()
    weeks = max(6, args.weeks)
    prior_weeks = weeks - RECENT_WEEKS

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    now = dt.datetime.now(dt.timezone.utc)

    L = [f"# Health Cloud referral leakage — {org_label}", "", PHI_BANNER, ""]

    model = detect_model(sf, args.model, args.object, args.referrer_field)
    if not model:
        L.append("_No referral model found: checked ClinicalServiceRequest, Lead with a Referral "
                 "record type, and custom *Referral__c — none had a referring-provider lookup. "
                 "Pass --model / --object / --referrer-field to point at yours._")
        report = "\n".join(L)
        print(report)
        if args.out:
            open(args.out, "w").write(report)
        return

    ref = model["referrer"]
    # The referrer's Name is allow-listed below, so refuse anything patient-shaped
    # (e.g. --referrer-field PatientId) before it can reach the select list.
    if any(x in _blob(ref) for x in ("patient", "participant", "member", "beneficiary")) \
            or "Lead" in (ref.get("referenceTo") or []):
        raise SystemExit(f"ERROR: {ref['name']} looks like a patient lookup — refusing to "
                         f"select its Name. Point --referrer-field at a provider/facility lookup.")
    rel_name = f"{ref['relationshipName']}.Name"
    appt = field_by_name(model["fields"], args.appointment_field) if args.appointment_field \
        else model["appt"]
    fields = ["Id", args.date_field, ref["name"], rel_name]
    if model["status"]:
        fields.append(model["status"])
    if model["converted"]:
        fields.append(model["converted"])
    if appt:
        fields.append(appt["name"])
    # The referrer's display name is a provider/facility, not a patient: allow it
    # explicitly. Everything else must pass the PHI guard as-is.
    assert_safe_fields(fields, extra_allow=(rel_name,))

    start = now - dt.timedelta(days=7 * weeks)
    where = [f"{args.date_field} >= {sf.soql_lit(start)}"]
    if model["rt_where"]:
        where.append(model["rt_where"])
    if args.where:
        where.append(f"({args.where})")
    recs = sf.soql(f"SELECT {', '.join(fields)} FROM {model['object']} "
                   f"WHERE {' AND '.join(where)}")

    model_label = {"csr": "ClinicalServiceRequest", "lead": "Lead (Referral record type)",
                   "custom": f"custom {model['object']}"}[model["model"]]
    L.append(f"_Generated {now:%Y-%m-%d %H:%M UTC} · API v{sf.version} · model: **{model_label}** · "
             f"referrer: `{ref['name']}` · {weeks} rolling weeks (last {RECENT_WEEKS} vs prior "
             f"{prior_weeks}) · {len(recs)} referral(s)_\n")
    if model["others"] and not args.referrer_field:
        L.append(f"_Other referrer lookups on this object: {', '.join(model['others'])} — rerun "
                 f"with `--referrer-field` to group by one of those instead._\n")

    # Bin by provider × rolling week (index 0 = oldest week, weeks-1 = most recent).
    by_prov = defaultdict(lambda: [0] * weeks)
    names = {}
    weekly_total = [0] * weeks
    no_referrer = 0
    for r in recs:
        d = parse_any(r.get(args.date_field))
        if not d:
            continue
        age_wk = int((now - d).total_seconds() // (7 * 86400))
        if not (0 <= age_wk < weeks):
            continue
        idx = weeks - 1 - age_wk
        weekly_total[idx] += 1
        pid = r.get(ref["name"])
        if not pid:
            no_referrer += 1
            continue
        by_prov[pid][idx] += 1
        names[pid] = sanitize(soql_get(r, rel_name), 60)

    stats = []
    for pid, wk in by_prov.items():
        prior, recent = sum(wk[:prior_weeks]), sum(wk[prior_weeks:])
        p_avg, r_avg = prior / prior_weeks, recent / RECENT_WEEKS
        stats.append({"name": names.get(pid, "—"), "wk": wk, "prior": prior, "recent": recent,
                      "chg": pct_change(r_avg, p_avg), "total": prior + recent})
    zero = [s for s in stats if s["recent"] == 0 and s["prior"] >= args.min_prior]
    dropped = [s for s in stats if s["recent"] > 0 and s["prior"] >= args.min_prior
               and s["chg"] is not None and s["chg"] < -args.drop_pct]
    new = [s for s in stats if s["prior"] == 0 and s["recent"] > 0]
    needs = len(zero) + len(dropped)

    banner = "⚠️  Needs attention" if needs else "✅  All clear"
    L.append(f"**{banner}** — {len(zero)} referrer(s) went to zero, {len(dropped)} dropped "
             f">{args.drop_pct:g}%, {len(new)} new referrer(s); {len(stats)} active referrer(s) "
             f"in the window.\n")

    def prov_table(rows, title):
        L.append(title)
        L.append(f"| Referring provider / facility | Prior {prior_weeks} wks | Last {RECENT_WEEKS} wks "
                 f"| Weekly rate Δ | Trend (oldest → newest) |")
        L.append("|---|---:|---:|---:|---|")
        for s in rows[: args.list_rows]:
            chg = f"{s['chg']:+.0f}%" if s["chg"] is not None else "new"
            L.append(f"| {s['name']} | {small_cell(s['prior'])} | {small_cell(s['recent'])} "
                     f"| {chg} | `{spark(s['wk'])}` |")
        if len(rows) > args.list_rows:
            L.append(f"\n_+{len(rows) - args.list_rows} more._")
        L.append("")

    # 1. Went to zero (biggest prior baseline first — biggest lost volume).
    if zero:
        prov_table(sorted(zero, key=lambda s: -s["prior"]),
                   f"## 🛑 Went to zero in the last {RECENT_WEEKS} weeks ({len(zero)})\n")
    # 2. Dropped.
    if dropped:
        prov_table(sorted(dropped, key=lambda s: s["chg"]),
                   f"## 📉 Dropped more than {args.drop_pct:g}% ({len(dropped)})\n")
    # 3. New referrers.
    if new:
        prov_table(sorted(new, key=lambda s: -s["recent"]),
                   f"## 🆕 New referrers in the last {RECENT_WEEKS} weeks ({len(new)})\n")

    # 4. Top referrers overall (context for the flags above).
    if stats:
        prov_table(sorted(stats, key=lambda s: -s["total"]),
                   f"## Top referrers by volume (top {args.list_rows})\n")
    if no_referrer:
        L.append(f"_{small_cell(no_referrer)} referral(s) in the window have no referring "
                 f"provider set — excluded from the per-provider tables._\n")

    # 5. Weekly volume, all referrers.
    mx = max(weekly_total) or 1
    L.append("## Weekly referral volume (all referrers)\n")
    L.append("| Week ending | Referrals | |")
    L.append("|---|---:|---|")
    for i, n in enumerate(weekly_total):
        end = now - dt.timedelta(days=7 * (weeks - 1 - i))
        cell = small_cell(n)
        bar = "█" * round(20 * n / mx) if cell == str(n) else ""  # no bar for suppressed cells
        L.append(f"| {end:%Y-%m-%d} | {cell} | {bar} |")
    L.append("")

    # 6. Status funnel.
    if model["status"] or model["converted"]:
        sched_w = csv_set(args.scheduled_statuses, SCHEDULED_WORDS)
        comp_w = csv_set(args.completed_statuses, COMPLETED_WORDS)
        stage_n = defaultdict(int)
        status_n = defaultdict(int)
        for r in recs:
            st = r.get(model["status"]) if model["status"] else None
            stage_n[stage_of(st, r.get(model["converted"]) if model["converted"] else False,
                             sched_w, comp_w)] += 1
            status_n[st or "(none)"] += 1
        total = len(recs) or 1
        reached_sched = stage_n["scheduled"] + stage_n["completed"]
        L.append("## Referral status funnel\n")
        L.append("| Stage | Referrals | Reached |")
        L.append("|---|---:|---:|")
        L.append(f"| Received | {small_cell(len(recs))} | 100% |")
        L.append(f"| Scheduled (or beyond) | {small_cell(reached_sched)} | {reached_sched/total*100:.0f}% |")
        L.append(f"| Completed | {small_cell(stage_n['completed'])} | {stage_n['completed']/total*100:.0f}% |")
        L.append(f"| Declined / cancelled | {small_cell(stage_n['lost'])} | {stage_n['lost']/total*100:.0f}% |")
        L.append("")
        L.append("| Raw status | Referrals | Mapped to |")
        L.append("|---|---:|---|")
        for st, n in sorted(status_n.items(), key=lambda x: -x[1]):
            L.append(f"| {sanitize(st, 40)} | {small_cell(n)} "
                     f"| {stage_of(None if st == '(none)' else st, False, sched_w, comp_w)} |")
        L.append("\n_Status → stage mapping is keyword-based; override with "
                 "`--scheduled-statuses` / `--completed-statuses`._\n")

    # 7. Referral → first appointment lag.
    if appt:
        lags = []
        for r in recs:
            a, c = parse_any(r.get(appt["name"])), parse_any(r.get(args.date_field))
            if a and c and a >= c:
                lags.append((a - c).total_seconds() / 86400.0)
        lags.sort()
        L.append(f"## Referral → first appointment lag (`{appt['name']}`)\n")
        if small_cell(len(lags)) != str(len(lags)) or not lags:
            L.append(f"_{small_cell(len(lags))} referral(s) have an appointment date — too few to "
                     f"report a lag without singling anyone out._\n")
        else:
            med = lags[len(lags) // 2]
            p90 = lags[min(len(lags) - 1, int(len(lags) * 0.9))]
            L.append(f"{len(lags)} referral(s) with an appointment date · median **{med:.1f} days** · "
                     f"p90 {p90:.1f} days · {len(recs) - len(lags)} without one yet.\n")
    else:
        L.append("_No first-appointment date field found on the referral object — lag not "
                 "computed (pass `--appointment-field` if you have one)._\n")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Referral leakage — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and needs:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
