#!/usr/bin/env python3
"""Read-only HubSpot CRM data-hygiene audit.

The HubSpot analog of salesforce-data-hygiene. Runs a set of independent checks
across Deals, Contacts, and Companies — each a Search API query whose `total` is
the offender count, plus a small clickable sample — merged under one
Needs-attention / All-clear banner, highest severity first.

Read-only. Standard library only. Auth via HUBSPOT_ACCESS_TOKEN (see hs_common.py).

Examples:
  python3 scripts/hygiene.py
  python3 scripts/hygiene.py --areas deals
  python3 scripts/hygiene.py --stale-days 45 --samples 8
"""

import argparse
import datetime as dt

from hs_common import HS

SEV_RANK = {"high": 0, "med": 1, "low": 2}
SEV_ICON = {"high": "🔴", "med": "🟠", "low": "🟡"}
# HubSpot object-type ids for building record URLs.
TYPE_ID = {"deals": "0-3", "contacts": "0-1", "companies": "0-2"}


def cs(hs, obj, filter_groups, props, sample):
    """Search: return (total offenders, sample results)."""
    body = {"filterGroups": filter_groups, "properties": props,
            "limit": max(1, min(sample, 100))}
    res = hs.post_json(f"/crm/v3/objects/{obj}/search", body)
    return res.get("total", 0), res.get("results", [])


def make_finding(hs, portal, obj, name, sev, filter_groups, label_props, sample):
    total, rows = cs(hs, obj, filter_groups, label_props, sample)
    if total == 0:
        return {"name": name, "severity": sev, "total": 0, "samples": []}
    samples = []
    for r in rows:
        p = r.get("properties", {})
        label = " · ".join(str(p[k]) for k in label_props if p.get(k)) or r.get("id")
        if portal:
            samples.append(f"[{label}](https://app.hubspot.com/contacts/{portal}/record/"
                           f"{TYPE_ID[obj]}/{r.get('id')})")
        else:
            samples.append(f"{label} (id {r.get('id')})")
    return {"name": name, "severity": sev, "total": total, "samples": samples}


# -- area checks ----------------------------------------------------------- #
# Each returns a list of findings. Filters use HubSpot operators
# (HAS_PROPERTY / NOT_HAS_PROPERTY / LT / GTE / EQ ...); multiple filterGroups OR.

def check_deals(hs, portal, cfg):
    out, s = [], cfg["samples"]
    now_ms = str(int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000))
    stale_ms = str(int((dt.datetime.now(dt.timezone.utc)
                        - dt.timedelta(days=cfg["stale_days"])).timestamp() * 1000))
    open_f = {"propertyName": "hs_is_closed", "operator": "EQ", "value": "false"}
    lbl = ["dealname", "dealstage"]

    out.append(make_finding(hs, portal, "deals", "Open deals with a past close date", "high",
               [{"filters": [open_f, {"propertyName": "closedate", "operator": "LT", "value": now_ms}]}],
               lbl, s))
    out.append(make_finding(hs, portal, "deals", "Open deals missing Amount", "med",
               [{"filters": [open_f, {"propertyName": "amount", "operator": "NOT_HAS_PROPERTY"}]}],
               lbl, s))
    out.append(make_finding(hs, portal, "deals", f"Open deals with no sales activity in {cfg['stale_days']}d",
               "med",
               [{"filters": [open_f, {"propertyName": "hs_last_sales_activity_timestamp",
                                      "operator": "LT", "value": stale_ms}]},
                {"filters": [open_f, {"propertyName": "hs_last_sales_activity_timestamp",
                                      "operator": "NOT_HAS_PROPERTY"}]}], lbl, s))
    out.append(make_finding(hs, portal, "deals", "Open deals with no owner", "med",
               [{"filters": [open_f, {"propertyName": "hubspot_owner_id", "operator": "NOT_HAS_PROPERTY"}]}],
               lbl, s))
    return out


def check_contacts(hs, portal, cfg):
    out, s = [], cfg["samples"]
    lbl = ["email", "firstname", "lastname"]
    out.append(make_finding(hs, portal, "contacts", "Contacts missing Email", "med",
               [{"filters": [{"propertyName": "email", "operator": "NOT_HAS_PROPERTY"}]}], lbl, s))
    out.append(make_finding(hs, portal, "contacts", "Contacts with no Email and no Phone (uncontactable)",
               "med",
               [{"filters": [{"propertyName": "email", "operator": "NOT_HAS_PROPERTY"},
                             {"propertyName": "phone", "operator": "NOT_HAS_PROPERTY"}]}], lbl, s))
    out.append(make_finding(hs, portal, "contacts", "Contacts with no owner", "low",
               [{"filters": [{"propertyName": "hubspot_owner_id", "operator": "NOT_HAS_PROPERTY"}]}], lbl, s))
    return out


def check_companies(hs, portal, cfg):
    out, s = [], cfg["samples"]
    lbl = ["name", "domain"]
    out.append(make_finding(hs, portal, "companies", "Companies missing Domain", "med",
               [{"filters": [{"propertyName": "domain", "operator": "NOT_HAS_PROPERTY"}]}], lbl, s))
    out.append(make_finding(hs, portal, "companies", "Companies with no owner", "low",
               [{"filters": [{"propertyName": "hubspot_owner_id", "operator": "NOT_HAS_PROPERTY"}]}], lbl, s))
    out.append(make_finding(hs, portal, "companies", "Companies missing Industry", "low",
               [{"filters": [{"propertyName": "industry", "operator": "NOT_HAS_PROPERTY"}]}], lbl, s))
    return out


AREAS = {"deals": ("Deals", check_deals), "contacts": ("Contacts", check_contacts),
         "companies": ("Companies", check_companies)}


def main():
    ap = argparse.ArgumentParser(description="Read-only HubSpot data-hygiene audit.")
    ap.add_argument("--areas", default="deals,contacts,companies",
                    help="Comma list of areas: deals,contacts,companies (default all).")
    ap.add_argument("--stale-days", type=int, default=30,
                    help="No-activity threshold in days for stale deals (default 30).")
    ap.add_argument("--samples", type=int, default=5,
                    help="Sample offending records to list per check (default 5).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if any high-severity check has offenders (alert-only schedulers).")
    args = ap.parse_args()

    areas = [a.strip().lower() for a in args.areas.split(",") if a.strip()]
    unknown = [a for a in areas if a not in AREAS]
    if unknown:
        raise SystemExit(f"ERROR: unknown area(s): {', '.join(unknown)}. Valid: {', '.join(AREAS)}")

    hs = HS.connect()
    try:
        portal = hs.get_json("/account-info/v3/details").get("portalId")
    except Exception:
        portal = None
    label = f"portal {portal}" if portal else "hubspot"
    cfg = {"samples": args.samples, "stale_days": args.stale_days}

    sections, total_issues, total_records, high_hit = [], 0, 0, False
    for a in areas:
        title, fn = AREAS[a]
        L = [f"## {title}"]
        try:
            findings = fn(hs, portal, cfg)
        except Exception as e:
            L.append(f"\n_Check errored: {str(e).splitlines()[0]}_\n")
            sections.append("\n".join(L))
            continue
        hits = [f for f in findings if f["total"] > 0]
        hits.sort(key=lambda f: SEV_RANK[f["severity"]])
        if not hits:
            L.append(f"\n_Clean — {len(findings)} check(s) ran, no offenders._\n")
        else:
            for f in hits:
                total_issues += 1
                total_records += f["total"]
                if f["severity"] == "high":
                    high_hit = True
                L.append(f"\n**{SEV_ICON[f['severity']]} {f['name']} — {f['total']:,}**")
                if f["samples"]:
                    L.append("")
                    for smp in f["samples"]:
                        L.append(f"- {smp}")
                    if f["total"] > len(f["samples"]):
                        L.append(f"- _…+{f['total'] - len(f['samples']):,} more_")
            L.append("")
        sections.append("\n".join(L))

    now = dt.datetime.now(dt.timezone.utc)
    banner = "⚠️  Needs attention" if total_issues else "✅  All clear"
    head = [f"# HubSpot data-hygiene audit — {label}",
            f"_Generated {now:%Y-%m-%d %H:%M UTC} · areas: {', '.join(areas)} · "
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
            f"<title>Data hygiene — {html.escape(label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}a{color:#58a6ff;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and high_hit:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
