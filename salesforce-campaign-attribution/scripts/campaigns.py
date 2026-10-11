#!/usr/bin/env python3
"""Salesforce campaign attribution — which campaigns actually produced pipeline?

For every Campaign running (or started) in the window, joins member engagement,
sourced and influenced opportunities, and spend into one scorecard:

  * Members     — CampaignMember counts by Status, and responders (HasResponded).
  * Sourced     — Opportunities whose primary campaign source (Opportunity.CampaignId)
                  is the campaign: count, pipeline $, closed-won $.
  * Influenced  — CampaignInfluence rows (Customizable Campaign Influence), default
                  model or --influence-model; auto-detected, degrades to a note.
  * Cost        — ActualCost (falls back to BudgetedCost) → cost per response,
                  cost per sourced opp, pipeline multiple, won ROI.
  * Rollups     — by Campaign.Type and by top-level parent campaign (hierarchy).
  * Ranking     — best campaigns by sourced pipeline; worst by spend efficiency.

Leads with a Needs-attention / All-clear banner: any campaign whose spend exceeds
--min-cost but has produced zero pipeline. Read-only (SOQL SELECTs). Standard
library only. Auth via the `sf` CLI or SF_ACCESS_TOKEN/SF_INSTANCE_URL (see
sf_common.py).

Examples:
  python3 scripts/campaigns.py --target-org snap-prod
  python3 scripts/campaigns.py --days 180 --min-cost 5000
  python3 scripts/campaigns.py --where "Type='Webinar'" --influence-model MyModel
"""

import argparse
import datetime as dt
import json
from collections import Counter, defaultdict

from sf_common import SF, soql_get

# Desired Campaign fields; intersected with what the org exposes so a restricted
# profile (e.g. no cost-field FLS) degrades instead of erroring.
CAMPAIGN_FIELDS = ["Id", "Name", "Type", "Status", "IsActive", "StartDate", "EndDate",
                   "ParentId", "Parent.Name", "BudgetedCost", "ActualCost",
                   "NumberOfLeads", "NumberOfContacts", "NumberOfResponses",
                   "OwnerId", "Owner.Name"]
CHUNK = 150  # ids per IN (...) clause — keeps the GET URL comfortably short


def available_fields(sf, sobject):
    """Field API names the running user can see on an SObject (empty set if N/A)."""
    try:
        d = sf.get_json(f"/services/data/v{sf.version}/sobjects/{sobject}/describe")
        fields = d.get("fields", [])
        # Include relationship names (Owner, Account, Parent) so dotted fields
        # like Owner.Name survive the root check; describe only lists OwnerId etc.
        return ({f["name"] for f in fields}
                | {f["relationshipName"] for f in fields if f.get("relationshipName")})
    except Exception:
        return set()


def selectable(desired, have):
    """Keep dotted relationship fields whose root (…Id) field exists, plus plain fields."""
    out = []
    for f in desired:
        if "." in f:
            root = f.split(".")[0]
            if root in have or f"{root}Id" in have:
                out.append(f)
        elif f in have:
            out.append(f)
    return out


def chunks(seq, n=CHUNK):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def in_list(ids):
    return ", ".join(f"'{i}'" for i in ids)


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
    """(cost, source) — ActualCost when set, else BudgetedCost, else 0."""
    act, bud = c.get("ActualCost") or 0, c.get("BudgetedCost") or 0
    if act:
        return float(act), "actual"
    if bud:
        return float(bud), "budgeted"
    return 0.0, "none"


def influence_model(sf, wanted):
    """Return (model_id, label) for CampaignInfluence, or (None, reason) if unavailable."""
    try:
        rows = sf.soql("SELECT Id, DeveloperName, MasterLabel, IsDefaultModel "
                       "FROM CampaignInfluenceModel")
    except Exception as e:
        return None, f"Customizable Campaign Influence not available ({first_line(e)})"
    if not rows:
        return None, "Customizable Campaign Influence has no models configured"
    if wanted:
        for r in rows:
            if wanted in (r.get("DeveloperName"), r.get("MasterLabel")):
                return r["Id"], r.get("MasterLabel") or wanted
        return None, f"influence model '{wanted}' not found"
    for r in rows:
        if r.get("IsDefaultModel"):
            return r["Id"], r.get("MasterLabel") or r.get("DeveloperName")
    return rows[0]["Id"], rows[0].get("MasterLabel") or rows[0].get("DeveloperName")


def main():
    ap = argparse.ArgumentParser(description="Salesforce campaign attribution — which campaigns produced pipeline.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--days", type=int, default=90,
                    help="Campaigns active or started in the last N days (default 90).")
    ap.add_argument("--where", default="", help="Extra SOQL filter on Campaign, e.g. \"Type='Webinar'\".")
    ap.add_argument("--min-cost", type=float, default=0,
                    help="Flag campaigns with spend > this and zero pipeline (default 0 = any spend).")
    ap.add_argument("--min-age-days", type=int, default=14,
                    help="Only flag zero-pipeline campaigns that started at least N days ago (default 14).")
    ap.add_argument("--influence-model", help="CampaignInfluenceModel DeveloperName/label (default: the default model).")
    ap.add_argument("--top", type=int, default=10, help="Rows in the best / worst rankings (default 10).")
    ap.add_argument("--list-rows", type=int, default=25, help="Rows in the per-campaign table (default 25).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if a campaign with spend > --min-cost has zero pipeline.")
    args = ap.parse_args()

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date()
    c0 = (today - dt.timedelta(days=args.days)).isoformat()
    notes = []

    # 1. Campaigns in scope: started in the window, ended in the window, or still
    #    active with no end date — and not starting in the future.
    have = available_fields(sf, "Campaign")
    fields = selectable(CAMPAIGN_FIELDS, have) if have else CAMPAIGN_FIELDS
    for f in ("ActualCost", "BudgetedCost"):
        if have and f not in have:
            notes.append(f"Campaign.{f} not visible to this user — cost metrics may read 0.")
    where = (f"(StartDate >= {c0} OR EndDate >= {c0} OR (IsActive = true AND EndDate = null)) "
             f"AND (StartDate = null OR StartDate <= {today.isoformat()})")
    if args.where:
        where += f" AND ({args.where})"
    camps = sf.soql(f"SELECT {', '.join(fields)} FROM Campaign WHERE {where}")
    ids = [c["Id"] for c in camps]

    # Per-campaign accumulator.
    M = {c["Id"]: {"members": 0, "responded": 0, "status": Counter(),
                   "src_n": 0, "src_amt": 0.0, "open_amt": 0.0, "won_n": 0, "won_amt": 0.0,
                   "inf_n": 0, "inf_amt": 0.0, "inf_won": 0.0} for c in camps}

    # 2. Members by Status / HasResponded (aggregate, chunked by campaign id).
    member_ok = True
    for ch in chunks(ids):
        try:
            rows = sf.soql("SELECT CampaignId, Status, HasResponded, COUNT(Id) n FROM CampaignMember "
                           f"WHERE CampaignId IN ({in_list(ch)}) GROUP BY CampaignId, Status, HasResponded")
        except Exception as e:
            member_ok = False
            notes.append(f"CampaignMember not readable ({first_line(e)}) — using Campaign rollup counts.")
            break
        for r in rows:
            m = M.get(r.get("CampaignId"))
            if m is None:
                continue
            n = r.get("n") or 0
            m["members"] += n
            m["status"][r.get("Status") or "(none)"] += n
            if r.get("HasResponded"):
                m["responded"] += n
    if not member_ok:
        for c in camps:
            m = M[c["Id"]]
            m["members"] = (c.get("NumberOfLeads") or 0) + (c.get("NumberOfContacts") or 0)
            m["responded"] = c.get("NumberOfResponses") or 0
            m["status"] = Counter()

    # 3. Sourced opportunities (primary campaign source), all-time for these campaigns.
    for ch in chunks(ids):
        try:
            rows = sf.soql("SELECT CampaignId, IsClosed, IsWon, COUNT(Id) n, SUM(Amount) amt "
                           f"FROM Opportunity WHERE CampaignId IN ({in_list(ch)}) "
                           "GROUP BY CampaignId, IsClosed, IsWon")
        except Exception as e:
            notes.append(f"Opportunity.CampaignId not queryable ({first_line(e)}) — sourced pipeline skipped.")
            break
        for r in rows:
            m = M.get(r.get("CampaignId"))
            if m is None:
                continue
            n, amt = r.get("n") or 0, float(r.get("amt") or 0)
            m["src_n"] += n
            m["src_amt"] += amt
            if r.get("IsWon"):
                m["won_n"] += n
                m["won_amt"] += amt
            elif not r.get("IsClosed"):
                m["open_amt"] += amt

    # 4. Influenced opportunities (Customizable Campaign Influence) — detect & degrade.
    model_id, model_label = influence_model(sf, args.influence_model) if ids else (None, "no campaigns")
    influence_on = model_id is not None
    if influence_on:
        inf_opps = defaultdict(set)
        for ch in chunks(ids):
            try:
                rows = sf.soql("SELECT CampaignId, OpportunityId, RevenueShare, Opportunity.IsWon "
                               f"FROM CampaignInfluence WHERE ModelId = '{model_id}' "
                               f"AND CampaignId IN ({in_list(ch)})")
            except Exception as e:
                influence_on = False
                model_label = f"CampaignInfluence not queryable ({first_line(e)})"
                break
            for r in rows:
                m = M.get(r.get("CampaignId"))
                if m is None:
                    continue
                inf_opps[r["CampaignId"]].add(r.get("OpportunityId"))
                share = float(r.get("RevenueShare") or 0)
                m["inf_amt"] += share
                if soql_get(r, "Opportunity.IsWon", False) is True:
                    m["inf_won"] += share
        for cid, s in inf_opps.items():
            M[cid]["inf_n"] = len(s)
    if not influence_on:
        notes.append(f"Influenced pipeline skipped: {model_label}.")

    # Parent hierarchy: walk ParentId up to the top-level campaign (max 5 levels),
    # fetching ancestors that fall outside the date window.
    names = {c["Id"]: c.get("Name") for c in camps}
    parent = {c["Id"]: c.get("ParentId") for c in camps}
    has_hierarchy = any(parent.values())
    if has_hierarchy:
        for _ in range(5):
            missing = {p for p in parent.values() if p and p not in parent}
            if not missing:
                break
            try:
                for ch in chunks(missing):
                    for p in sf.soql(f"SELECT Id, Name, ParentId FROM Campaign WHERE Id IN ({in_list(ch)})"):
                        names[p["Id"]], parent[p["Id"]] = p.get("Name"), p.get("ParentId")
            except Exception as e:
                notes.append(f"Parent campaigns not readable ({first_line(e)}) — hierarchy partial.")
                break
            for p in missing - set(parent):
                parent[p] = None  # unreadable ancestor — stop the walk there

    def root(cid):
        seen = set()
        while parent.get(cid) and cid not in seen:
            seen.add(cid)
            cid = parent[cid]
        return names.get(cid) or cid

    # Derived per-campaign metrics.
    rows = []
    for c in camps:
        m = M[c["Id"]]
        cost, src = campaign_cost(c)
        start = c.get("StartDate")
        age = (today - dt.date.fromisoformat(start)).days if start else None
        pipe_total = m["src_amt"] + m["inf_amt"]
        flagged = (cost > args.min_cost and cost > 0 and pipe_total == 0
                   and (age is None or age >= args.min_age_days))
        rows.append({"c": c, "m": m, "cost": cost, "cost_src": src, "age": age,
                     "pipe_total": pipe_total, "flag": flagged})
    flagged = [r for r in rows if r["flag"]]

    tot = Counter()
    for r in rows:
        m = r["m"]
        for k in ("members", "responded", "src_n", "src_amt", "won_n", "won_amt", "inf_n", "inf_amt"):
            tot[k] += m[k]
        tot["cost"] += r["cost"]

    L = [f"# Salesforce campaign attribution — {org_label}",
         f"_Campaigns active/started in last {args.days}d · generated {now:%Y-%m-%d %H:%M UTC} · "
         f"API v{sf.version} · {len(camps)} campaign(s) · influence: "
         f"{model_label if influence_on else 'off'}_\n"]
    banner = "⚠️  Needs attention" if flagged else "✅  All clear"
    L.append(f"**{banner}** — {len(flagged)} campaign(s) with spend > {money(args.min_cost)} "
             f"and zero pipeline (started ≥ {args.min_age_days}d ago).")
    L.append(f"\n**Spend {money(tot['cost'])}** → {tot['responded']:,} response(s) · "
             f"{tot['src_n']:,} sourced opp(s) · sourced pipeline **{money(tot['src_amt'])}** · "
             f"won **{money(tot['won_amt'])}**"
             + (f" · influenced pipeline {money(tot['inf_amt'])}" if influence_on else "")
             + f" · pipeline multiple {ratio(tot['src_amt'], tot['cost'], '{:.1f}×')}.")
    for n in notes:
        L.append(f"- _{n}_")
    L.append("")

    if not camps:
        L.append("_No campaigns in scope._")

    # Zero-pipeline spend (lead with the risk).
    if flagged:
        flagged.sort(key=lambda r: -r["cost"])
        L.append("## ⚠️ Spend with zero pipeline\n")
        L.append("| Campaign | Type | Started | Cost | Members | Responses |")
        L.append("|---|---|---|---:|---:|---:|")
        for r in flagged[: args.list_rows]:
            c, m = r["c"], r["m"]
            L.append(f"| {sanitize(c.get('Name'), 50)} | {sanitize(c.get('Type') or '—')} | "
                     f"{c.get('StartDate') or '—'} | {money(r['cost'])}"
                     f"{'*' if r['cost_src'] == 'budgeted' else ''} | {m['members']:,} | {m['responded']:,} |")
        if len(flagged) > args.list_rows:
            L.append(f"\n_+{len(flagged) - args.list_rows} more._")
        L.append("")

    # Best / worst rankings.
    if rows:
        best = sorted([r for r in rows if r["m"]["src_amt"] > 0],
                      key=lambda r: (r["m"]["src_amt"], r["m"]["won_amt"]), reverse=True)
        if best:
            L.append(f"## 🏆 Best — top {args.top} by sourced pipeline\n")
            L.append("| Campaign | Type | Sourced opps | Pipeline | Won | Cost | Multiple | ROI |")
            L.append("|---|---|---:|---:|---:|---:|---:|---:|")
            for r in best[: args.top]:
                c, m = r["c"], r["m"]
                roi = ratio(m["won_amt"] - r["cost"], r["cost"], "{:+.0%}") if r["cost"] else "—"
                L.append(f"| {sanitize(c.get('Name'), 50)} | {sanitize(c.get('Type') or '—')} | "
                         f"{m['src_n']} | {money(m['src_amt'])} | {money(m['won_amt'])} | "
                         f"{money(r['cost'])} | {ratio(m['src_amt'], r['cost'], '{:.1f}×')} | {roi} |")
            L.append("")
        worst = sorted([r for r in rows if r["cost"] > 0],
                       key=lambda r: (r["pipe_total"] / r["cost"], -r["cost"]))
        if worst:
            L.append(f"## Worst — top {args.top} by pipeline per $ spent (lowest first)\n")
            L.append("| Campaign | Type | Cost | Responses | $/response | Pipeline (src+infl) | Multiple |")
            L.append("|---|---|---:|---:|---:|---:|---:|")
            for r in worst[: args.top]:
                c, m = r["c"], r["m"]
                L.append(f"| {sanitize(c.get('Name'), 50)} | {sanitize(c.get('Type') or '—')} | "
                         f"{money(r['cost'])} | {m['responded']:,} | {ratio(r['cost'], m['responded'])} | "
                         f"{money(r['pipe_total'])} | {ratio(r['pipe_total'], r['cost'], '{:.1f}×')} |")
            L.append("")

    # Rollup helper (by Type, by parent).
    def rollup(title, keyfn, label):
        agg = defaultdict(Counter)
        for r in rows:
            a = agg[keyfn(r)]
            a["campaigns"] += 1
            for k in ("members", "responded", "src_n", "src_amt", "won_amt", "inf_amt"):
                a[k] += r["m"][k]
            a["cost"] += r["cost"]
        if not agg:
            return
        L.append(f"## {title}\n")
        L.append(f"| {label} | Campaigns | Members | Responses | Sourced opps | Pipeline | Won"
                 + (" | Influenced" if influence_on else "") + " | Cost | $/response | $/opp | ROI |")
        L.append("|---|" + "---:|" * (10 + (1 if influence_on else 0)))
        for k in sorted(agg, key=lambda x: -agg[x]["src_amt"]):
            a = agg[k]
            roi = ratio(a["won_amt"] - a["cost"], a["cost"], "{:+.0%}") if a["cost"] else "—"
            L.append(f"| {sanitize(k, 50)} | {a['campaigns']} | {a['members']:,} | {a['responded']:,} | "
                     f"{a['src_n']} | {money(a['src_amt'])} | {money(a['won_amt'])}"
                     + (f" | {money(a['inf_amt'])}" if influence_on else "")
                     + f" | {money(a['cost'])} | {ratio(a['cost'], a['responded'])} | "
                     f"{ratio(a['cost'], a['src_n'])} | {roi} |")
        L.append("")

    rollup("By campaign type", lambda r: r["c"].get("Type") or "(no type)", "Type")
    if has_hierarchy:
        rollup("By parent campaign (top of hierarchy)", lambda r: root(r["c"]["Id"]), "Parent campaign")
    elif rows:
        L.append("_No campaign hierarchy in use (no ParentId set) — parent rollup skipped._\n")


    # Member status mix across all campaigns.
    status_tot = Counter()
    for r in rows:
        status_tot.update(r["m"]["status"])
    if status_tot:
        L.append("## Member status mix (all campaigns)\n")
        L.append("| Status | Members |")
        L.append("|---|---:|")
        for s, n in status_tot.most_common():
            L.append(f"| {sanitize(s)} | {n:,} |")
        L.append("")

    # Full per-campaign scorecard.
    if rows:
        rows.sort(key=lambda r: (-r["m"]["src_amt"], -r["cost"]))
        L.append(f"## Per-campaign scorecard ({len(rows)})\n")
        L.append("| Campaign | Type | Parent | Members | Resp | Resp% | Src opps | Pipeline | Won"
                 + (" | Infl opps | Infl $" if influence_on else "")
                 + " | Cost | $/resp | $/opp | ROI |")
        L.append("|---|---|---|" + "---:|" * (10 + (2 if influence_on else 0)))
        for r in rows[: args.list_rows]:
            c, m = r["c"], r["m"]
            roi = ratio(m["won_amt"] - r["cost"], r["cost"], "{:+.0%}") if r["cost"] else "—"
            flag = " ⚠️" if r["flag"] else ""
            L.append(f"| {sanitize(c.get('Name'), 45)}{flag} | {sanitize(c.get('Type') or '—')} | "
                     f"{sanitize(soql_get(c, 'Parent.Name'), 30)} | {m['members']:,} | {m['responded']:,} | "
                     f"{ratio(m['responded'] * 100, m['members'], '{:.0f}%')} | {m['src_n']} | "
                     f"{money(m['src_amt'])} | {money(m['won_amt'])}"
                     + (f" | {m['inf_n']} | {money(m['inf_amt'])}" if influence_on else "")
                     + f" | {money(r['cost'])}{'*' if r['cost_src'] == 'budgeted' else ''} | "
                     f"{ratio(r['cost'], m['responded'])} | {ratio(r['cost'], m['src_n'])} | {roi} |")
        if len(rows) > args.list_rows:
            L.append(f"\n_+{len(rows) - args.list_rows} more campaign(s) (raise --list-rows)._")
        L.append("\n_Cost = ActualCost, or BudgetedCost where marked *. ROI = (won − cost) / cost on "
                 "sourced opps; multiple = pipeline / cost._\n")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Campaign attribution — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and flagged:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
