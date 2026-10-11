#!/usr/bin/env python3
"""Salesforce HCP engagement / field-coverage report (Life Sciences, Health Cloud).

For med-device / pharma field teams: is every healthcare professional (HCP) in a
rep's book actually being seen, and at the cadence their tier calls for?

  1. Detect the HCP model — Health Cloud `HealthcareProvider`, Person Accounts on
     a provider record type, or Contacts matched by a --hcp-filter SOQL fragment.
  2. Collect touches — completed Tasks + past Events (WhoId / WhatId) and, where
     the org has it, the Life Sciences / Consumer Goods `Visit` object.
  3. Per HCP: last touch, touches in the --days period vs a call target (flat
     --target-calls, or per-tier --tier-targets on a detected Tier/Segment field).
  4. Per rep (record owner, or Enterprise Territory Management with --by
     territory): HCPs in book, uncovered beyond --stale-days, call attainment,
     coverage % — ranked by coverage gap. Plus coverage % by tier and the list
     of uncovered top-tier HCPs.

HCP *names* are printed: providers are business contacts, not patients. The
provider select list is still run through phi_guard.assert_safe_fields with
`Name` as the only explicit allowance, so a misconfigured --hcp-filter can't
pull birthdates, emails or free text. No activity Subject/Description is read.

Read-only (SOQL SELECTs + describe). Standard library only. Auth via the `sf`
CLI or SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/hcp.py --target-org lsc-prod
  python3 scripts/hcp.py --tier-field Tier__c --tier-targets "A=4,B=2,C=1"
  python3 scripts/hcp.py --hcp-filter "RecordType.DeveloperName='HCP'" --stale-days 45
  python3 scripts/hcp.py --by territory --activity-where "Type='Call'"
"""

import argparse
import datetime as dt
import re
from collections import defaultdict

from sf_common import SF, parse_sf_dt, soql_get
from phi_guard import assert_safe_fields

# Picklist names that look like an HCP tier/segment, best match first.
TIER_HINTS = [re.compile(p, re.I) for p in (r"tier", r"segment", r"decile", r"target_?class")]
# Account record types that look like a provider/HCP person account.
PROVIDER_RT_HINT = re.compile(r"provider|hcp|physician|practitioner|prescriber|doctor|surgeon|clinician",
                              re.I)
NO_TIER = "(all)"


def describe(sf, sobject):
    """{field_name: field_describe} for a queryable sobject, or None if absent/hidden."""
    try:
        d = sf.get_json(f"/services/data/v{sf.version}/sobjects/{sobject}/describe")
    except Exception:
        return None
    if not d.get("queryable", True):
        return None
    return {f["name"]: f for f in d.get("fields", [])}


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def pct(a, b):
    return f"{100.0 * a / b:.0f}%" if b else "—"


def detect_tier(fields, explicit):
    """Return (tier_field_or_None, ordered_tier_values)."""
    if explicit:
        if "." in explicit:  # relationship path, e.g. Account.Tier__c — trust it
            return explicit, []
        f = fields.get(explicit)
        if not f:
            raise SystemExit(f"ERROR: --tier-field {explicit} not visible on the HCP object.")
        return explicit, [v["value"] for v in f.get("picklistValues", []) if v.get("active", True)]
    for rx in TIER_HINTS:
        for name, f in fields.items():
            if f.get("type") == "picklist" and rx.search(name):
                return name, [v["value"] for v in f.get("picklistValues", []) if v.get("active", True)]
    return None, []


def provider_record_types(sf, explicit):
    """Account record-type ids for provider person accounts. Returns (ids, labels)."""
    try:
        rts = sf.soql("SELECT Id, DeveloperName, Name FROM RecordType "
                      "WHERE SobjectType = 'Account' AND IsActive = true")
    except Exception:
        return [], []
    want = {x.strip().lower() for x in explicit.split(",") if x.strip()} if explicit else None
    hit = []
    for r in rts:
        dev, lbl = (r.get("DeveloperName") or ""), (r.get("Name") or "")
        if want is not None:
            if dev.lower() in want or lbl.lower() in want:
                hit.append(r)
        elif PROVIDER_RT_HINT.search(dev) or PROVIDER_RT_HINT.search(lbl):
            hit.append(r)
    return [r["Id"] for r in hit], [r.get("DeveloperName") for r in hit]


# -- HCP model loaders ------------------------------------------------------ #
# Each returns (hcps, model_label, tier_field, tier_values). An HCP is a dict:
#   id, name, owner_id, owner, tier, parties (ids an activity may point at),
#   account (for territory mapping).

def _select(sf, sobject, fields, where):
    # Name (provider name) and owner-name paths are the only allowances: HCPs are
    # business contacts, never patients. Anything else PHI-shaped is refused.
    allow = [f for f in fields if f == "Name" or f.lower().endswith("owner.name")]
    assert_safe_fields(fields, extra_allow=allow)
    q = f"SELECT {', '.join(fields)} FROM {sobject}" + (f" WHERE {where}" if where else "")
    return sf.soql(q)


def load_healthcare_provider(sf, fields, args):
    tier_field, tier_vals = detect_tier(fields, args.tier_field)
    # PractitionerId is the person (Contact/Account); AccountId is often the
    # facility — only fall back to it when there's no practitioner link, or every
    # provider at a hospital would be "covered" by one visit to the hospital.
    link = "PractitionerId" if "PractitionerId" in fields else (
        "AccountId" if "AccountId" in fields else None)
    acct = "AccountId" if "AccountId" in fields else link
    if "OwnerId" in fields:
        own_id, own_name = "OwnerId", "Owner.Name"
    elif "AccountId" in fields:
        own_id, own_name = "Account.OwnerId", "Account.Owner.Name"
    else:
        raise SystemExit("ERROR: HealthcareProvider has neither OwnerId nor AccountId visible.")
    sel = ["Id", "Name", own_id, own_name] + [f for f in {link, acct, tier_field} if f]
    where = ["IsActive = true"] if "IsActive" in fields else []
    if args.where:
        where.append(f"({args.where})")
    rows = _select(sf, "HealthcareProvider", sel, " AND ".join(where))
    hcps = []
    for r in rows:
        parties = {r["Id"]}
        if link and r.get(link):
            parties.add(r[link])
        hcps.append({"id": r["Id"], "name": r.get("Name"), "owner_id": soql_get(r, own_id, None),
                     "owner": soql_get(r, own_name), "parties": parties,
                     "tier": (soql_get(r, tier_field, None) if tier_field else None),
                     "account": r.get(acct) if acct else None})
    return hcps, f"HealthcareProvider (link: {link or 'none'})", tier_field, tier_vals


def load_person_accounts(sf, fields, args):
    rt_ids, rt_labels = provider_record_types(sf, args.provider_record_types)
    if not rt_ids:
        return None
    tier_field, tier_vals = detect_tier(fields, args.tier_field)
    sel = ["Id", "Name", "OwnerId", "Owner.Name", "PersonContactId"] + ([tier_field] if tier_field else [])
    ids = ", ".join(f"'{x}'" for x in rt_ids)
    where = f"IsPersonAccount = true AND RecordTypeId IN ({ids})"
    if args.where:
        where += f" AND ({args.where})"
    rows = _select(sf, "Account", sel, where)
    hcps = [{"id": r["Id"], "name": r.get("Name"), "owner_id": r.get("OwnerId"),
             "owner": soql_get(r, "Owner.Name"),
             "parties": {r["Id"]} | ({r["PersonContactId"]} if r.get("PersonContactId") else set()),
             "tier": (soql_get(r, tier_field, None) if tier_field else None), "account": r["Id"]}
            for r in rows]
    return hcps, f"Person Accounts (record types: {', '.join(rt_labels)})", tier_field, tier_vals


def load_contacts(sf, fields, args):
    tier_field, tier_vals = detect_tier(fields, args.tier_field)
    sel = ["Id", "Name", "OwnerId", "Owner.Name", "AccountId"] + ([tier_field] if tier_field else [])
    where = f"({args.hcp_filter})" + (f" AND ({args.where})" if args.where else "")
    rows = _select(sf, "Contact", sel, where)
    # Only the Contact id is a party: AccountId is usually the practice/hospital,
    # and an activity on it shouldn't count as seeing every HCP there.
    hcps = [{"id": r["Id"], "name": r.get("Name"), "owner_id": r.get("OwnerId"),
             "owner": soql_get(r, "Owner.Name"), "parties": {r["Id"]},
             "tier": (soql_get(r, tier_field, None) if tier_field else None),
             "account": r.get("AccountId")} for r in rows]
    return hcps, f"Contacts matching --hcp-filter ({sanitize(args.hcp_filter, 80)})", tier_field, tier_vals


def load_hcps(sf, args):
    model = args.hcp_model
    if model == "auto" and args.hcp_filter:
        model = "contact"
    tried = []
    if model in ("auto", "healthcareprovider"):
        f = describe(sf, "HealthcareProvider")
        if f:
            res = load_healthcare_provider(sf, f, args)
            if res[0] or model == "healthcareprovider":
                return res
            tried.append("HealthcareProvider (0 active rows)")
        else:
            tried.append("HealthcareProvider (not present)")
    if model in ("auto", "personaccount"):
        f = describe(sf, "Account")
        if f and "IsPersonAccount" in f:
            res = load_person_accounts(sf, f, args)
            if res and (res[0] or model == "personaccount"):
                return res
            tried.append("Person Accounts (no provider record type / rows)")
        else:
            tried.append("Person Accounts (not enabled)")
    if model == "contact":
        if not args.hcp_filter:
            raise SystemExit("ERROR: --hcp-model contact needs --hcp-filter \"<SOQL WHERE fragment>\".")
        return load_contacts(sf, describe(sf, "Contact") or {}, args)
    raise SystemExit("ERROR: no HCP model detected — tried " + "; ".join(tried)
                     + ". Pass --hcp-filter \"<Contact WHERE fragment>\" (e.g. "
                       "\"RecordType.DeveloperName='HCP'\") or --provider-record-types.")


# -- touches ---------------------------------------------------------------- #

def collect_touches(sf, party_to_hcp, since, args):
    """hcp id -> list of touch dates (UTC date). Returns (touches, sources_used)."""
    touches = defaultdict(list)
    used = []
    since_d = since.date().isoformat()
    for sobject, extra in (("Task", " AND IsClosed = true"), ("Event", "")):
        f = describe(sf, sobject)
        if not f:
            continue
        where = f"ActivityDate >= {since_d} AND ActivityDate <= TODAY{extra}"
        if args.activity_where:
            where += f" AND ({args.activity_where})"
        # Ids + dates only: no Subject/Description is ever selected.
        sel = ["Id", "WhoId", "WhatId", "ActivityDate"]
        assert_safe_fields(sel)
        try:
            rows = sf.soql(f"SELECT {', '.join(sel)} FROM {sobject} WHERE {where}")
        except Exception as e:
            used.append(f"{sobject} (query failed: {str(e).splitlines()[0]})")
            continue
        n = 0
        for r in rows:
            d = r.get("ActivityDate")
            hits = {party_to_hcp[p] for p in (r.get("WhoId"), r.get("WhatId")) if p in party_to_hcp}
            for h in hits:  # one record touching via both Who and What counts once
                touches[h].append(dt.date.fromisoformat(d[:10]))
                n += 1
        used.append(f"{sobject} ({n} HCP touch(es))")
    if not args.no_visits:
        f = describe(sf, "Visit")
        if f:
            link = next((x for x in ("PlaceId", "AccountId", "ContactId") if x in f), None)
            when = next((x for x in ("ActualVisitStartTime", "PlannedVisitStartTime") if x in f), None)
            if link and when:
                sel = ["Id", link, when]
                assert_safe_fields(sel)
                now_lit = sf.soql_lit(dt.datetime.now(dt.timezone.utc))
                try:
                    rows = sf.soql(f"SELECT {', '.join(sel)} FROM Visit WHERE {when} >= "
                                   f"{sf.soql_lit(since)} AND {when} <= {now_lit}")
                    n = 0
                    for r in rows:
                        h = party_to_hcp.get(r.get(link))
                        d = parse_sf_dt(r.get(when))
                        if h and d:
                            touches[h].append(d.astimezone(dt.timezone.utc).date())
                            n += 1
                    used.append(f"Visit via {link}/{when} ({n} HCP touch(es))")
                except Exception as e:
                    used.append(f"Visit (query failed: {str(e).splitlines()[0]})")
    return touches, used


def territory_reps(sf, hcps):
    """Enterprise Territory Management: hcp id -> [(user_id, user_label)]."""
    try:
        ota = sf.soql("SELECT ObjectId, Territory2Id, Territory2.Name FROM ObjectTerritory2Association")
        uta = sf.soql("SELECT UserId, User.Name, Territory2Id FROM UserTerritory2Association "
                      "WHERE IsActive = true")
    except Exception as e:
        raise SystemExit(f"ERROR: --by territory but Territory2 objects aren't queryable: "
                         f"{str(e).splitlines()[0]}")
    terr_of = defaultdict(set)
    terr_name = {}
    for a in ota:
        terr_of[a["ObjectId"]].add(a["Territory2Id"])
        terr_name[a["Territory2Id"]] = soql_get(a, "Territory2.Name")
    users_in = defaultdict(set)
    for u in uta:
        users_in[u["Territory2Id"]].add((u["UserId"], soql_get(u, "User.Name")))
    out = {}
    for h in hcps:
        reps = []
        for t in terr_of.get(h.get("account"), ()):
            for uid, uname in users_in.get(t, ()):
                reps.append((uid, f"{uname} ({terr_name.get(t, t)})"))
        out[h["id"]] = reps or [(None, "(no territory)")]
    return out


def parse_tier_targets(s):
    out = {}
    for part in (s or "").split(","):
        if "=" in part:
            k, v = part.rsplit("=", 1)
            out[k.strip().lower()] = float(v)
    return out


def main():
    ap = argparse.ArgumentParser(description="Salesforce HCP engagement / field-coverage report.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--days", type=int, default=30,
                    help="Call-frequency period in days: touches are counted against the target over "
                         "this window (default 30).")
    ap.add_argument("--stale-days", type=int, default=60,
                    help="An HCP with no touch in this many days is uncovered (default 60).")
    ap.add_argument("--target-calls", type=float, default=2,
                    help="Call target per HCP per --days period when no tier target applies (default 2).")
    ap.add_argument("--tier-field", help="Tier/segment field on the HCP object (default: auto-detect a "
                                         "picklist named like Tier/Segment/Decile). Dotted paths allowed.")
    ap.add_argument("--tier-targets", default="",
                    help="Per-tier call targets per period, e.g. \"A=4,B=2,C=1\" (case-insensitive).")
    ap.add_argument("--top-tiers", default="",
                    help="Comma list of tier values that count as top tier (default: first picklist value).")
    ap.add_argument("--hcp-model", default="auto",
                    choices=["auto", "healthcareprovider", "personaccount", "contact"],
                    help="Force the HCP data model (default auto: HealthcareProvider, then provider "
                         "Person Accounts, then Contacts via --hcp-filter).")
    ap.add_argument("--hcp-filter", default="",
                    help="SOQL WHERE fragment selecting HCP Contacts, e.g. \"RecordType.DeveloperName='HCP'\". "
                         "Implies --hcp-model contact.")
    ap.add_argument("--provider-record-types", default="",
                    help="Account record types (DeveloperName or label) for provider Person Accounts "
                         "(default: auto-detect names like Provider/HCP/Physician).")
    ap.add_argument("--where", default="", help="Extra SOQL filter ANDed into the HCP query.")
    ap.add_argument("--activity-where", default="",
                    help="Extra SOQL filter on Tasks/Events, e.g. \"Type='Call'\" to count only calls.")
    ap.add_argument("--no-visits", action="store_true", help="Ignore the Visit object even if present.")
    ap.add_argument("--by", default="owner", choices=["owner", "territory"],
                    help="Assign HCPs to reps by record owner (default) or Territory2 membership.")
    ap.add_argument("--list-rows", type=int, default=25, help="Rows per detail table (default 25).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if any top-tier HCP is uncovered beyond --stale-days.")
    args = ap.parse_args()

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date()

    hcps, model_label, tier_field, tier_vals = load_hcps(sf, args)

    # Tier bookkeeping. Without a tier field every HCP is one tier, and that
    # tier is "top" — so --fail-exit still means "a covered book went uncovered".
    for h in hcps:
        h["tier"] = str(h["tier"] or "(blank)") if tier_field else NO_TIER
    if args.top_tiers:
        top_labels = [t.strip() for t in args.top_tiers.split(",") if t.strip()]
    elif tier_field:
        first = tier_vals[0] if tier_vals else (sorted({h["tier"] for h in hcps} - {"(blank)"}) or [None])[0]
        top_labels = [first] if first else []
    else:
        top_labels = [NO_TIER]
    top = {t.lower() for t in top_labels}
    tier_targets = parse_tier_targets(args.tier_targets)

    party_to_hcp = {}
    for h in hcps:
        for p in h["parties"]:
            party_to_hcp[p] = h["id"]
    since = now - dt.timedelta(days=max(args.days, args.stale_days))
    touches, sources = collect_touches(sf, party_to_hcp, since, args) if hcps else ({}, [])

    period_start = today - dt.timedelta(days=args.days)
    stale_cutoff = today - dt.timedelta(days=args.stale_days)
    for h in hcps:
        ds = touches.get(h["id"], [])
        h["last"] = max(ds) if ds else None
        h["calls"] = sum(1 for d in ds if d > period_start)
        h["target"] = tier_targets.get(h["tier"].lower(), args.target_calls)
        h["covered"] = h["last"] is not None and h["last"] > stale_cutoff
        h["top"] = h["tier"].lower() in top

    # Rep assignment.
    if args.by == "territory":
        reps_of = territory_reps(sf, hcps)
    else:
        reps_of = {h["id"]: [(h["owner_id"], h["owner"])] for h in hcps}
    by_rep = defaultdict(lambda: {"hcps": 0, "uncov": 0, "top_uncov": 0, "calls": 0, "target": 0.0})
    for h in hcps:
        for _uid, label in reps_of[h["id"]]:
            r = by_rep[label]
            r["hcps"] += 1
            r["uncov"] += 0 if h["covered"] else 1
            r["top_uncov"] += 1 if (h["top"] and not h["covered"]) else 0
            r["calls"] += h["calls"]
            r["target"] += h["target"]

    uncovered = [h for h in hcps if not h["covered"]]
    top_uncovered = [h for h in uncovered if h["top"]]
    covered_n = len(hcps) - len(uncovered)
    tot_calls = sum(h["calls"] for h in hcps)
    tot_target = sum(h["target"] for h in hcps)

    L = [f"# Salesforce HCP engagement — {org_label}",
         f"_Generated {now:%Y-%m-%d %H:%M UTC} · API v{sf.version} · {len(hcps)} HCP(s) · "
         f"period {args.days}d · stale after {args.stale_days}d · reps by {args.by}_\n"]
    banner = "⚠️  Needs attention" if top_uncovered else "✅  All clear"
    L.append(f"**{banner}** — coverage {pct(covered_n, len(hcps))} ({covered_n}/{len(hcps)} seen in "
             f"{args.stale_days}d), {len(top_uncovered)} top-tier HCP(s) uncovered, call attainment "
             f"{pct(tot_calls, tot_target)} ({tot_calls} vs target {tot_target:g}).\n")
    L.append("**Detected:** HCP model = " + model_label
             + f" · tier field = {tier_field or 'none (flat --target-calls)'}"
             + (f" · top tier = {', '.join(top_labels) or 'none'}" if tier_field else "")
             + f" · touch sources = {', '.join(sources) or 'none'}\n")

    if not hcps:
        L.append("_No HCPs in scope._")
    else:
        # 1. Reps ranked by coverage gap.
        reps = sorted(by_rep.items(), key=lambda kv: (-kv[1]["top_uncov"], -kv[1]["uncov"],
                                                      kv[1]["calls"] - kv[1]["target"]))
        L.append("## Reps by coverage gap\n")
        L.append("| Rep | HCPs | Uncovered | Top-tier uncovered | Coverage | Calls | Target | Attainment |")
        L.append("|---|---:|---:|---:|---:|---:|---:|---:|")
        for label, r in reps[: args.list_rows]:
            L.append(f"| {sanitize(label)} | {r['hcps']} | {r['uncov']} | {r['top_uncov']} "
                     f"| {pct(r['hcps'] - r['uncov'], r['hcps'])} | {r['calls']} | {r['target']:g} "
                     f"| {pct(r['calls'], r['target'])} |")
        if len(reps) > args.list_rows:
            L.append(f"\n_+{len(reps) - args.list_rows} more rep(s)._")
        L.append("")

        # 2. Coverage by tier.
        by_tier = defaultdict(lambda: [0, 0, 0, 0.0])
        for h in hcps:
            t = by_tier[h["tier"]]
            t[0] += 1
            t[1] += 1 if h["covered"] else 0
            t[2] += h["calls"]
            t[3] += h["target"]
        order = {v: i for i, v in enumerate(tier_vals)}
        L.append("## Coverage by tier\n")
        L.append("| Tier | HCPs | Covered | Coverage | Calls/HCP | Target/HCP | Attainment |")
        L.append("|---|---:|---:|---:|---:|---:|---:|")
        for t in sorted(by_tier, key=lambda x: (order.get(x, 999), x)):
            n, c, calls, tgt = by_tier[t]
            mark = " ⭐" if t.lower() in top and tier_field else ""
            L.append(f"| {sanitize(t)}{mark} | {n} | {c} | {pct(c, n)} | {calls / n:.1f} "
                     f"| {tgt / n:g} | {pct(calls, tgt)} |")
        L.append("")

        # 3. Uncovered top-tier HCPs (the --fail-exit list).
        def hcp_row(h):
            last = f"{(today - h['last']).days}d ago" if h["last"] else "never (in window)"
            reps_txt = "; ".join(lbl for _u, lbl in reps_of[h["id"]])
            return (f"| {sanitize(h['name'])} | {sanitize(h['tier'])} | {last} | {h['calls']}/{h['target']:g} "
                    f"| {sanitize(reps_txt, 60)} |")

        never_first = lambda h: (h["last"] is not None, h["last"] or dt.date.min)  # noqa: E731
        if top_uncovered:
            L.append(f"## ⚠️ Top-tier HCPs not seen in {args.stale_days}d ({len(top_uncovered)})\n")
            L.append("| HCP | Tier | Last touch | Calls/target | Rep |")
            L.append("|---|---|---|---:|---|")
            for h in sorted(top_uncovered, key=never_first)[: args.list_rows]:
                L.append(hcp_row(h))
            if len(top_uncovered) > args.list_rows:
                L.append(f"\n_+{len(top_uncovered) - args.list_rows} more._")
            L.append("")

        # 4. Other uncovered HCPs.
        rest = [h for h in uncovered if not h["top"]]
        if rest:
            L.append(f"## Other HCPs not seen in {args.stale_days}d ({len(rest)})\n")
            L.append("| HCP | Tier | Last touch | Calls/target | Rep |")
            L.append("|---|---|---|---:|---|")
            for h in sorted(rest, key=never_first)[: args.list_rows]:
                L.append(hcp_row(h))
            if len(rest) > args.list_rows:
                L.append(f"\n_+{len(rest) - args.list_rows} more._")
            L.append("")

        # 5. Covered but under call target (frequency gap, not coverage gap).
        under = [h for h in hcps if h["covered"] and h["calls"] < h["target"]]
        if under:
            under.sort(key=lambda h: (not h["top"], h["calls"] - h["target"]))
            L.append(f"## Seen, but under call target this period ({len(under)})\n")
            L.append("| HCP | Tier | Last touch | Calls/target | Rep |")
            L.append("|---|---|---|---:|---|")
            for h in under[: args.list_rows]:
                L.append(hcp_row(h))
            if len(under) > args.list_rows:
                L.append(f"\n_+{len(under) - args.list_rows} more._")
            L.append("")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>HCP engagement — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and top_uncovered:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
