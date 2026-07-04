#!/usr/bin/env python3
"""Read-only Salesforce CRM data-hygiene audit.

A morning "your CRM is lying to you" report. Runs a set of independent **checks**
across the standard GTM objects (Opportunity, Account, Contact, Lead), each a
SOQL count + a small sample of offending records, and merges them under one
Needs-attention / All-clear banner — highest-severity findings first.

Every check is guarded: the object is described first and a sub-check is skipped
cleanly if a field it needs isn't visible to the running user, so a trimmed or
permission-restricted org degrades instead of erroring.

Read-only (SOQL SELECTs, including COUNT()/GROUP BY aggregates). Standard library
only. Auth via the `sf` CLI or SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/hygiene.py --target-org snap-prod
  python3 scripts/hygiene.py --areas opps,leads        # just the pipeline-rot checks
  python3 scripts/hygiene.py --stale-days 45 --samples 8
"""

import argparse
import datetime as dt
import urllib.parse

from sf_common import SF, soql_get

SEV_RANK = {"high": 0, "med": 1, "low": 2}
SEV_ICON = {"high": "🔴", "med": "🟠", "low": "🟡"}


def describe_fields(sf, sobject):
    try:
        d = sf.get_json(f"/services/data/v{sf.version}/sobjects/{sobject}/describe")
        return {f["name"] for f in d.get("fields", [])}, d.get("queryable", True)
    except Exception:
        return set(), False


def count(sf, sobject, where):
    q = f"SELECT COUNT() FROM {sobject} WHERE {where}"
    path = f"/services/data/v{sf.version}/query/?q={urllib.parse.quote(q)}"
    return sf.get_json(path).get("totalSize", 0)


def sample(sf, sobject, where, fields, limit):
    return sf.soql(f"SELECT {', '.join(fields)} FROM {sobject} WHERE {where} "
                   f"ORDER BY CreatedDate DESC LIMIT {limit}")


def finding(sf, base, sobject, name, severity, where, label_fields, limit):
    """Run one check: total offenders + a labelled sample. Returns dict or None."""
    total = count(sf, sobject, where)
    if total == 0:
        return {"name": name, "severity": severity, "total": 0, "samples": []}
    rows = sample(sf, sobject, where, ["Id"] + label_fields, limit)
    samples = []
    for r in rows:
        label = " · ".join(str(soql_get(r, f)) for f in label_fields if soql_get(r, f) != "—") \
            or r.get("Id")
        samples.append(f"[{label}]({base}/{r.get('Id')})")
    return {"name": name, "severity": severity, "total": total, "samples": samples}


# -- area checks ----------------------------------------------------------- #
# Each returns a list of finding dicts (offender count + sample), guarded by the
# fields the running user can actually see.

def check_opps(sf, base, have, cfg):
    out, lim, sd = [], cfg["samples"], cfg["stale_days"]
    open_ = "IsClosed = false"
    if "CloseDate" in have:
        out.append(finding(sf, base, "Opportunity", "Open opps with a past CloseDate",
                           "high", f"{open_} AND CloseDate < TODAY", ["Name", "StageName"], lim))
    if "Amount" in have:
        out.append(finding(sf, base, "Opportunity", "Open opps missing Amount",
                           "med", f"{open_} AND Amount = null", ["Name", "StageName"], lim))
    if "NextStep" in have:
        out.append(finding(sf, base, "Opportunity", "Open opps with no Next Step",
                           "low", f"{open_} AND NextStep = null", ["Name", "StageName"], lim))
    if "LastActivityDate" in have:
        out.append(finding(sf, base, "Opportunity", f"Open opps with no activity in {sd}d",
                           "med", f"{open_} AND (LastActivityDate = null OR LastActivityDate < LAST_N_DAYS:{sd})",
                           ["Name", "StageName"], lim))
    return [o for o in out if o]


def check_accounts(sf, base, have, cfg):
    out, lim = [], cfg["samples"]
    if "OwnerId" in have:
        out.append(finding(sf, base, "Account", "Accounts owned by an inactive user",
                           "med", "Owner.IsActive = false", ["Name"], lim))
    if "Industry" in have:
        out.append(finding(sf, base, "Account", "Accounts missing Industry",
                           "low", "Industry = null", ["Name"], lim))
    return [o for o in out if o]


def check_contacts(sf, base, have, cfg):
    out, lim = [], cfg["samples"]
    if "Email" in have:
        out.append(finding(sf, base, "Contact", "Contacts missing Email",
                           "med", "Email = null", ["Name", "Account.Name"], lim))
    if "AccountId" in have:
        out.append(finding(sf, base, "Contact", "Contacts with no Account (orphans)",
                           "low", "AccountId = null", ["Name", "Email"], lim))
    # Duplicate-email aggregate (only if Email visible).
    if "Email" in have:
        try:
            q = ("SELECT Email, COUNT(Id) ct FROM Contact WHERE Email != null "
                 "GROUP BY Email HAVING COUNT(Id) > 1 ORDER BY COUNT(Id) DESC LIMIT 200")
            rows = sf.soql(q)
            if rows:
                samples = [f"{r.get('Email')} ×{r.get('ct')}" for r in rows[: cfg["samples"]]]
                out.append({"name": "Duplicate contact emails (same Email on 2+ contacts)",
                            "severity": "med", "total": len(rows), "samples": samples})
        except Exception:
            pass
    return [o for o in out if o]


def check_leads(sf, base, have, cfg):
    out, lim, sd = [], cfg["samples"], cfg["stale_days"]
    open_ = "IsConverted = false"
    if "LastActivityDate" in have:
        out.append(finding(sf, base, "Lead", f"Open leads unworked + aging (>{sd}d, no activity)",
                           "high", f"{open_} AND LastActivityDate = null AND CreatedDate < LAST_N_DAYS:{sd}",
                           ["Name", "Company"], lim))
    if {"Email", "Phone"} <= have:
        out.append(finding(sf, base, "Lead", "Open leads with no Email and no Phone (uncontactable)",
                           "med", f"{open_} AND Email = null AND Phone = null", ["Name", "Company"], lim))
    if "OwnerId" in have:
        out.append(finding(sf, base, "Lead", "Open leads owned by an inactive user",
                           "med", f"{open_} AND Owner.IsActive = false", ["Name", "Company"], lim))
    return [o for o in out if o]


AREAS = {
    "opps": ("Opportunity", "Opportunities", check_opps),
    "accounts": ("Account", "Accounts", check_accounts),
    "contacts": ("Contact", "Contacts", check_contacts),
    "leads": ("Lead", "Leads", check_leads),
}


def main():
    ap = argparse.ArgumentParser(description="Read-only Salesforce data-hygiene audit.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--areas", default="opps,accounts,contacts,leads",
                    help="Comma list of areas to audit: opps,accounts,contacts,leads (default all).")
    ap.add_argument("--stale-days", type=int, default=30,
                    help="No-activity threshold in days for stale opps / aging leads (default 30).")
    ap.add_argument("--samples", type=int, default=5,
                    help="Sample offending records to list per check (default 5).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if any high-severity check has offenders (alert-only schedulers).")
    args = ap.parse_args()

    areas = [a.strip().lower() for a in args.areas.split(",") if a.strip()]
    unknown = [a for a in areas if a not in AREAS]
    if unknown:
        raise SystemExit(f"ERROR: unknown area(s): {', '.join(unknown)}. Valid: {', '.join(AREAS)}")

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    cfg = {"samples": args.samples, "stale_days": args.stale_days}

    sections, total_issues, total_records, high_hit = [], 0, 0, False
    for a in areas:
        sobject, title, fn = AREAS[a]
        have, queryable = describe_fields(sf, sobject)
        L = [f"## {title}"]
        if not queryable or not have:
            L.append("\n_Not queryable / no visible fields for this user — skipped._\n")
            sections.append("\n".join(L))
            continue
        try:
            findings = fn(sf, sf.base, have, cfg)
        except Exception as e:
            L.append(f"\n_Check errored: {e}_\n")
            sections.append("\n".join(L))
            continue
        hits = [f for f in findings if f["total"] > 0]
        hits.sort(key=lambda f: SEV_RANK[f["severity"]])
        if not hits:
            ran = len(findings)
            L.append(f"\n_Clean — {ran} check(s) ran, no offenders._\n")
        else:
            for f in hits:
                total_issues += 1
                total_records += f["total"]
                if f["severity"] == "high":
                    high_hit = True
                L.append(f"\n**{SEV_ICON[f['severity']]} {f['name']} — {f['total']:,}**")
                if f["samples"]:
                    L.append("")
                    for s in f["samples"]:
                        L.append(f"- {s}")
                    if f["total"] > len(f["samples"]):
                        L.append(f"- _…+{f['total'] - len(f['samples']):,} more_")
            L.append("")
        sections.append("\n".join(L))

    now = dt.datetime.now(dt.timezone.utc)
    banner = "⚠️  Needs attention" if total_issues else "✅  All clear"
    head = [f"# Salesforce data-hygiene audit — {org_label}",
            f"_Generated {now:%Y-%m-%d %H:%M UTC} · API v{sf.version} · areas: {', '.join(areas)} · "
            f"stale threshold {args.stale_days}d_\n",
            f"**{banner}** — {total_issues} check(s) with offenders, {total_records:,} record(s) total.\n"]

    report = "\n".join(head) + "\n" + "\n".join(sections)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Data hygiene — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}a{color:#58a6ff;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and high_hit:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
