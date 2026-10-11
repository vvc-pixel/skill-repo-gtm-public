#!/usr/bin/env python3
"""Salesforce adverse-event / product-complaint triage screen (compliance alert).

Finds recent open Cases that *read like* an adverse event (AE) or product
complaint but have not been routed into the AE/complaint record type or queue —
the cases that can quietly blow a regulatory reporting clock.

  1. Detect routing — AE/complaint Case record types and queues, from
     --ae-record-types / --ae-queues or auto-detected by name (Adverse,
     Complaint, Pharmacovigilance, Safety, ...). Cases already there are skipped.
  2. Screen — a deterministic keyword/regex pass (AE_TERMS + --extra-terms) over
     Subject + Description (+ any --text-fields) of open Cases created in --days.
     Matching runs on the raw text in memory; the raw text is never printed.
  3. Report — suspected unrouted cases, worst first: serious-term hits, then
     least time left on the --report-hours clock. Each with matched terms, age vs
     clock, owner/queue, product, and a **redacted, truncated** snippet so the
     caller (Claude) can do the semantic second pass: true AE vs noise.

PHI: Case free text goes through phi_guard.redact() before it is printed;
patients appear only as pseudonyms (Contact -> P-xxxxxx); every select list is
checked with assert_safe_fields(). This is a screening aid, not a
pharmacovigilance system — see SKILL.md.

Read-only (SOQL SELECTs + describe). Standard library only. Auth via the `sf`
CLI or SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/ae_triage.py --target-org pharma-prod
  python3 scripts/ae_triage.py --ae-record-types Adverse_Event,Product_Complaint --ae-queues "PV Intake"
  python3 scripts/ae_triage.py --days 7 --extra-terms "dizzy,numbness" --report-hours 15
"""

import argparse
import datetime as dt
import re
from collections import Counter

from sf_common import SF, parse_sf_dt, soql_get
from phi_guard import PHI_BANNER, assert_safe_fields, pseudonym, redact, small_cell

# Screening vocabulary: (label, regex, serious). "Serious" terms map loosely to
# the regulatory notion of a serious AE (death, hospitalization, life-threatening)
# and sort first. This is a recall-oriented net, not a classifier — noise is
# expected and is what the semantic second pass is for.
AE_TERMS = [
    ("death", r"\b(death|died|dies|deceased|fatal(ity)?|passed away)\b", True),
    ("hospitalized", r"\bhospitali[sz](ed|ation)\b|\badmitted to (the )?hospital\b|"
                     r"\bemergency room\b|\bER visit\b|\bICU\b", True),
    ("life-threatening", r"\blife[- ]threatening\b", True),
    ("anaphylaxis", r"\banaphyla(xis|ctic)\b", True),
    ("overdose", r"\bover[- ]?dos(e|ed|ing)\b", True),
    ("seizure", r"\bseizures?\b", True),
    ("injury", r"\binjur(y|ies|ed)\b|\bhurt\b", False),
    ("allergic", r"\ballerg(y|ic|ies)\b", False),
    ("reaction", r"\breactions?\b", False),
    ("side effect", r"\bside[- ]effects?\b", False),
    ("adverse", r"\badverse\b", False),
    ("rash", r"\brash(es)?\b|\bhives\b", False),
    ("burn", r"\bburn(s|ed|t|ing)?\b", False),
    ("bleeding", r"\bbleed(ing|s)?\b|\bhemorrhag", False),
    ("swelling", r"\bswell(ing|ed)?\b", False),
    ("malfunction", r"\bmalfunction(s|ed|ing)?\b|\bstopped working\b|\bfailed to (deliver|dispense|fire|alarm)\b",
     False),
    ("defect", r"\bdefect(s|ive)?\b|\bbroken\b|\bcracked\b|\bleak(s|ed|ing)?\b", False),
    ("contamination", r"\bcontaminat(ed|ion)\b|\bforeign (matter|object|particle)", False),
    ("complaint", r"\bcomplain(t|ts|ed|ing)?\b", False),
    ("recall", r"\brecall(s|ed)?\b", False),
    ("lot number", r"\blot\s*(number|no\.?|#)|\bbatch\s*(number|no\.?|#)", False),
    ("wrong dose", r"\b(wrong|incorrect) (dose|dosage)\b|\bmedication error\b", False),
    ("pregnancy exposure", r"\bpregnan(t|cy)\b", False),
]
# Name patterns that mark a Case record type / queue as AE or complaint intake.
ROUTE_HINT = re.compile(r"adverse|complaint|pharmacovig|vigilance|\bpv\b|pv_|_pv|safety|\bmdr\b|"
                        r"product_?quality|\bae\b|ae_|_ae", re.I)
SNIPPET_CHARS = 300


def describe(sf, sobject):
    try:
        d = sf.get_json(f"/services/data/v{sf.version}/sobjects/{sobject}/describe")
    except Exception:
        return None
    return {f["name"]: f for f in d.get("fields", [])} if d.get("queryable", True) else None


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def compile_terms(extra):
    terms = [(lbl, re.compile(rx, re.I), serious) for lbl, rx, serious in AE_TERMS]
    for t in (extra or "").split(","):
        t = t.strip()
        if t:
            terms.append((t.lower(), re.compile(r"\b" + re.escape(t) + r"\b", re.I), False))
    return terms


def screen(text, terms):
    """Return (matched_labels, any_serious). Runs on raw text; nothing is printed here."""
    hits, serious = [], False
    for lbl, rx, ser in terms:
        if rx.search(text):
            hits.append(lbl)
            serious = serious or ser
    return hits, serious


def names_matching(rows, explicit):
    """Pick rows (with DeveloperName/Name) by an explicit comma list, else by ROUTE_HINT."""
    want = {x.strip().lower() for x in explicit.split(",") if x.strip()} if explicit else None
    out = []
    for r in rows:
        dev, lbl = (r.get("DeveloperName") or ""), (r.get("Name") or "")
        if want is not None:
            if dev.lower() in want or lbl.lower() in want:
                out.append(r)
        elif ROUTE_HINT.search(dev) or ROUTE_HINT.search(lbl):
            out.append(r)
    return out


def detect_routing(sf, args):
    """Returns (rt_ids, rt_labels, queue_ids, queue_labels). Neither query touches patient data."""
    try:
        rts = sf.soql("SELECT Id, DeveloperName, Name FROM RecordType "
                      "WHERE SobjectType = 'Case' AND IsActive = true")
    except Exception:
        rts = []
    try:
        qs = sf.soql("SELECT Id, DeveloperName, Name FROM Group WHERE Type = 'Queue'")
    except Exception:
        qs = []
    rt = names_matching(rts, args.ae_record_types)
    qu = names_matching(qs, args.ae_queues)
    return ({r["Id"] for r in rt}, [r.get("DeveloperName") or r.get("Name") for r in rt],
            {q["Id"] for q in qu}, [q.get("Name") or q.get("DeveloperName") for q in qu])


def hours_since(rec, now):
    d = parse_sf_dt(rec.get("CreatedDate"))
    return (now - d).total_seconds() / 3600.0 if d else 0.0


def is_queue(owner_id):
    return str(owner_id or "").startswith("00G")


def main():
    ap = argparse.ArgumentParser(description="Salesforce adverse-event / complaint triage screen.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--days", type=int, default=2, help="Screen open Cases created in the last N days (default 2).")
    ap.add_argument("--report-hours", type=float, default=24.0,
                    help="Internal reporting clock in hours from Case creation (default 24).")
    ap.add_argument("--ae-record-types", default="",
                    help="Comma list of AE/complaint Case record types (DeveloperName or label). "
                         "Default: auto-detect by name (Adverse/Complaint/PV/Safety...).")
    ap.add_argument("--ae-queues", default="",
                    help="Comma list of AE/complaint queues (Name or DeveloperName). Default: auto-detect by name.")
    ap.add_argument("--extra-terms", default="",
                    help="Comma list of extra screening terms (whole-word, case-insensitive).")
    ap.add_argument("--text-fields", default="",
                    help="Extra Case free-text fields to screen, e.g. Complaint_Details__c (redacted like Description).")
    ap.add_argument("--where", default="", help="Extra SOQL filter ANDed in, e.g. \"Origin != 'Internal'\".")
    ap.add_argument("--snippet-chars", type=int, default=SNIPPET_CHARS,
                    help=f"Truncate each redacted snippet to N chars (default {SNIPPET_CHARS}).")
    ap.add_argument("--list-rows", type=int, default=50, help="Max suspected cases listed (default 50).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if any suspected unrouted AE/complaint is found.")
    args = ap.parse_args()

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    now = dt.datetime.now(dt.timezone.utc)
    terms = compile_terms(args.extra_terms)

    have = describe(sf, "Case") or {}
    if not have:
        raise SystemExit("ERROR: Case is not queryable for this user.")
    rt_ids, rt_labels, q_ids, q_labels = detect_routing(sf, args)

    # Structured fields: ids, routing, owner, product. Patient linkage only as
    # ContactId (printed via pseudonym()). Account.Name is deliberately absent —
    # on a Person Account org it *is* the patient's name.
    struct = ["Id", "CaseNumber", "Status", "Priority", "Origin", "Type", "CreatedDate",
              "OwnerId", "Owner.Name"]
    struct += [f for f in ("RecordTypeId", "ContactId") if f in have]
    if "RecordTypeId" in have:
        struct.append("RecordType.DeveloperName")
    product_paths = []
    # Catalog product name, not the asset/serial: device serial numbers are a
    # HIPAA identifier, and Asset.Name is often free-typed ("J. Smith pump").
    if "ProductId" in have and have["ProductId"].get("relationshipName"):
        product_paths.append(f"{have['ProductId']['relationshipName']}.Name")
    if "AssetId" in have:
        product_paths.append("Asset.Product2.Name")
    # Free text: selected ONLY to be screened in memory and printed via redact().
    text = [f for f in ["Subject", "Description"] + [t.strip() for t in args.text_fields.split(",") if t.strip()]
            if f in have]
    notes = [f"{t.strip()} not on Case" for t in args.text_fields.split(",")
             if t.strip() and t.strip() not in have]
    fields = struct + product_paths + text
    assert_safe_fields(fields, extra_allow=product_paths + text)

    cutoff = now - dt.timedelta(days=args.days)
    where = f"IsClosed = false AND CreatedDate >= {sf.soql_lit(cutoff)}"
    if args.where:
        where += f" AND ({args.where})"
    try:
        cases = sf.soql(f"SELECT {', '.join(fields)} FROM Case WHERE {where} ORDER BY CreatedDate ASC")
    except Exception as e:
        # A product relationship can exist in describe but fail to traverse
        # (e.g. Product2 not visible) — retry without product fields.
        if not product_paths:
            raise
        product_paths, fields = [], struct + text
        cases = sf.soql(f"SELECT {', '.join(fields)} FROM Case WHERE {where} ORDER BY CreatedDate ASC")
        notes.append(f"(product fields dropped: {str(e).splitlines()[0][:80]})")

    routed, suspects = 0, []
    for c in cases:
        if c.get("RecordTypeId") in rt_ids or c.get("OwnerId") in q_ids:
            routed += 1
            continue
        raw = " — ".join(str(c.get(f) or "") for f in text)
        hits, serious = screen(raw, terms)
        if not hits:
            continue
        age = hours_since(c, now)
        suspects.append({
            "case": c, "hits": hits, "serious": serious, "age": age,
            "left": args.report_hours - age,
            # The only path from raw text to output: redact first, then truncate.
            "snippet": sanitize(redact(raw, limit=args.snippet_chars)),
            "product": next((soql_get(c, p) for p in product_paths if soql_get(c, p) != "—"), "—"),
        })
    suspects.sort(key=lambda s: (not s["serious"], s["left"]))
    past_clock = [s for s in suspects if s["left"] <= 0]
    serious_n = sum(1 for s in suspects if s["serious"])

    L = [f"# Salesforce adverse-event triage screen — {org_label}",
         f"_Generated {now:%Y-%m-%d %H:%M UTC} · API v{sf.version} · open Cases created in last "
         f"{args.days}d · reporting clock {args.report_hours:g}h_\n",
         PHI_BANNER + " Case text below is machine-redacted and truncated.\n"]
    banner = "⚠️  Needs attention" if suspects else "✅  All clear"
    L.append(f"**{banner}** — {len(suspects)} suspected AE/complaint case(s) not routed "
             f"({serious_n} with serious terms, {len(past_clock)} past the {args.report_hours:g}h clock). "
             f"Screened {len(cases) - routed} unrouted of {len(cases)} open case(s); {routed} already routed.\n")
    L.append("**Detected:** AE record types = " + (", ".join(rt_labels) or "none")
             + (" (explicit)" if args.ae_record_types else " (auto)")
             + " · AE queues = " + (", ".join(q_labels) or "none")
             + (" (explicit)" if args.ae_queues else " (auto)")
             + f" · screened text = {', '.join(text) or 'none'}"
             + f" · product = {', '.join(product_paths) or 'none'}"
             + (f" · notes: {', '.join(notes)}" if notes else "") + "\n")
    if not rt_ids and not q_ids:
        L.append("_No AE record type or queue detected — every open case was screened. Pass "
                 "--ae-record-types / --ae-queues so already-routed cases are skipped._\n")
    if not text:
        L.append("_No Subject/Description visible to this user — nothing could be screened._\n")

    if suspects:
        L.append("## ⚠️ Suspected unrouted AE / complaint cases\n")
        L.append("| Case | Token | Patient | Age | Clock | Serious | Matched terms | Product | Owner / queue | Status |")
        L.append("|---|---|---|---:|---|---|---|---|---|---|")
        for s in suspects[: args.list_rows]:
            c = s["case"]
            clock = (f"⛔ {-s['left']:.0f}h over" if s["left"] <= 0 else f"{s['left']:.0f}h left")
            owner = sanitize(soql_get(c, "Owner.Name")) + (" (queue)" if is_queue(c.get("OwnerId")) else "")
            patient = pseudonym(c.get("ContactId")) if c.get("ContactId") else "—"
            L.append(f"| {c.get('CaseNumber', '—')} | {pseudonym(c['Id'], 'C')} | {patient} | {s['age']:.0f}h "
                     f"| {clock} | {'🔴' if s['serious'] else ''} | {', '.join(s['hits'])} "
                     f"| {sanitize(s['product'], 40)} | {owner} | {sanitize(c.get('Status'))} |")
        if len(suspects) > args.list_rows:
            L.append(f"\n_+{len(suspects) - args.list_rows} more suspected case(s) (raise --list-rows)._")
        L.append("")

        L.append("## Redacted snippets for the semantic pass")
        L.append("_Judge each: likely AE / product complaint (route now) vs noise (e.g. 'reaction' to a price "
                 "change). Text is redacted; `[NAME]`, `[PHONE]`, `[DATE]` etc. are placeholders._\n")
        for s in suspects[: args.list_rows]:
            c = s["case"]
            L.append(f"- **{c.get('CaseNumber', '—')}** ({pseudonym(c['Id'], 'C')}, {sanitize(c.get('Origin'))}, "
                     f"{'serious, ' if s['serious'] else ''}matched: {', '.join(s['hits'])}) — {s['snippet']}")
        L.append("")

        # Where they're sitting — small counts suppressed.
        by_owner = Counter(f"{soql_get(s['case'], 'Owner.Name')}"
                           f"{' (queue)' if is_queue(s['case'].get('OwnerId')) else ''}" for s in suspects)
        L.append("## Suspected cases by owner / queue\n")
        L.append("| Owner / queue | Suspected |")
        L.append("|---|---:|")
        for owner, n in by_owner.most_common(args.list_rows):
            L.append(f"| {sanitize(owner)} | {small_cell(n)} |")
        L.append("")

        term_ct = Counter(t for s in suspects for t in s["hits"])
        L.append("## Matched terms\n")
        L.append("| Term | Cases |")
        L.append("|---|---:|")
        for t, n in term_ct.most_common():
            L.append(f"| {t} | {small_cell(n)} |")
        L.append("")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>AE triage — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and suspects:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
