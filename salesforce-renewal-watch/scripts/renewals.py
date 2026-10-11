#!/usr/bin/env python3
"""Salesforce renewal watch — what renews soon and looks unhealthy?

Finds renewals landing in the next --horizon-days and scores each renewal
account's health so the at-risk ones float to the top:

  * Renewal sources — open Opportunities with Type LIKE '%Renewal%' closing in
    the window (plus recently past-due ones), and/or Contracts whose EndDate
    falls in the window. Either source is optional; orgs lacking one degrade.
  * Health signals  — open Cases + high-priority / escalated cases, case volume
    trend (last --days vs prior --days), days since last activity on the
    account, renewal-opp stage vs days-to-close, and renewal amount vs the
    prior closed-won renewal (if one exists).
  * Risk ranking    — signals add up to a score; at/above --risk-score is
    "at risk". A Needs-attention banner leads with at-risk renewals inside
    --fail-within days.

Read-only (SOQL SELECTs). Standard library only. Auth via the `sf` CLI or
SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/renewals.py --target-org snap-prod
  python3 scripts/renewals.py --horizon-days 120 --owner "Dana Lee"
  python3 scripts/renewals.py --fail-exit           # red if an at-risk renewal is <= 30d out
"""

import argparse
import datetime as dt
from collections import defaultdict

from sf_common import SF, parse_sf_dt, soql_get

# Desired fields per object; intersected with what the org exposes so a trimmed
# profile (or an org without Contracts / Case escalation) degrades, not errors.
OPP_FIELDS = ["Id", "Name", "AccountId", "Account.Name", "StageName", "Amount",
              "CloseDate", "Probability", "Type", "OwnerId", "Owner.Name", "LastActivityDate"]
CONTRACT_FIELDS = ["Id", "ContractNumber", "AccountId", "Account.Name", "EndDate",
                   "Status", "StatusCode", "OwnerId", "Owner.Name"]
CASE_FIELDS = ["Id", "AccountId", "Priority", "IsEscalated", "IsClosed", "CreatedDate"]

HIGH_PRIORITY = {"high", "critical", "urgent", "p1", "sev1", "severity 1"}
OVERDUE_DAYS = 30          # also pull open renewal opps up to this far past CloseDate
# Stage-vs-time expectation: with <= N days to close, probability should be >= P.
STAGE_LAG = [(30, 60), (60, 40)]
CHUNK = 200                # ids per IN (...) clause


def money(v):
    return f"{v:,.0f}" if isinstance(v, (int, float)) else "—"


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def soql_str(v):
    return str(v).replace("\\", "\\\\").replace("'", "\\'")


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
    """Keep dotted relationship fields whose root (Id) field exists, plus plain fields."""
    out = []
    for f in desired:
        if "." in f:
            root = f.split(".")[0]
            if root in have or f"{root}Id" in have:
                out.append(f)
        elif f in have:
            out.append(f)
    return out


def owner_clause(owner):
    """--owner accepts a User Id (005…) or a name fragment (LIKE match)."""
    if not owner:
        return ""
    if owner.startswith("005") and len(owner) in (15, 18):
        return f"OwnerId = '{soql_str(owner)}'"
    return f"Owner.Name LIKE '%{soql_str(owner)}%'"


def chunks(ids, n=CHUNK):
    ids = list(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def in_list(ids):
    return ", ".join(f"'{soql_str(x)}'" for x in ids)


def to_date(s):
    try:
        return dt.date.fromisoformat(str(s)[:10]) if s else None
    except ValueError:
        return None


def stage_probs(sf):
    """Best-effort default probability per stage label (for opps missing Probability)."""
    try:
        rows = sf.soql("SELECT MasterLabel, DefaultProbability FROM OpportunityStage "
                       "WHERE IsActive = true")
    except Exception:
        return {}
    return {r["MasterLabel"]: (r.get("DefaultProbability") or 0) for r in rows}


def main():
    ap = argparse.ArgumentParser(description="Salesforce renewal watch: upcoming renewals ranked by risk.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--horizon-days", type=int, default=90,
                    help="Look this many days ahead for renewals (default 90).")
    ap.add_argument("--days", type=int, default=30,
                    help="Case-trend window: last N days vs the prior N (default 30).")
    ap.add_argument("--owner", help="Restrict to one owner: User Id (005…) or a name fragment.")
    ap.add_argument("--renewal-type", default="%Renewal%",
                    help="Opportunity.Type LIKE pattern for renewal opps (default '%%Renewal%%').")
    ap.add_argument("--where", default="", help="Extra SOQL filter ANDed into the renewal-opp query.")
    ap.add_argument("--stale-days", type=int, default=30,
                    help="Account with no activity in this many days is a risk signal (default 30).")
    ap.add_argument("--risk-score", type=int, default=4,
                    help="A renewal scoring at/above this counts as at-risk (default 4).")
    ap.add_argument("--fail-within", type=int, default=30,
                    help="With --fail-exit, go red when an at-risk renewal is within N days (default 30).")
    ap.add_argument("--list-rows", type=int, default=50, help="Rows per table (default 50).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if an at-risk renewal is within --fail-within days.")
    args = ap.parse_args()

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date()
    end = today + dt.timedelta(days=args.horizon_days)
    notes = []
    own = owner_clause(args.owner)

    # 1. Renewal opportunities (needs Opportunity.Type).
    have_opp = available_fields(sf, "Opportunity")
    use_opps = "Type" in have_opp
    opps = []
    if use_opps:
        fields = selectable(OPP_FIELDS, have_opp)
        where = (f"IsClosed = false AND Type LIKE '{soql_str(args.renewal_type)}' "
                 f"AND CloseDate >= {(today - dt.timedelta(days=OVERDUE_DAYS)).isoformat()} "
                 f"AND CloseDate <= {end.isoformat()}")
        if own:
            where += f" AND {own}"
        if args.where:
            where += f" AND ({args.where})"
        try:
            opps = sf.soql(f"SELECT {', '.join(fields)} FROM Opportunity WHERE {where} ORDER BY CloseDate")
        except Exception as e:
            use_opps = False
            notes.append(f"Renewal-opportunity query failed ({str(e).splitlines()[0]}) — using Contracts only.")
    else:
        notes.append("Opportunity.Type is not available — renewal opps skipped; using Contract.EndDate only.")

    # 2. Contracts ending in the window.
    have_con = available_fields(sf, "Contract")
    use_contracts = "EndDate" in have_con
    contracts = []
    if use_contracts:
        fields = selectable(CONTRACT_FIELDS, have_con)
        where = f"EndDate >= {today.isoformat()} AND EndDate <= {end.isoformat()}"
        if "StatusCode" in have_con:
            where += " AND StatusCode = 'Activated'"
        if own and "OwnerId" in have_con:
            where += f" AND {own}"
        try:
            contracts = sf.soql(f"SELECT {', '.join(fields)} FROM Contract WHERE {where} ORDER BY EndDate")
        except Exception as e:
            use_contracts = False
            notes.append(f"Contract query failed ({str(e).splitlines()[0]}) — using renewal opps only.")
    else:
        notes.append("Contract object/EndDate not available — using renewal opportunities only.")

    # 3. Merge into one renewal per account (opps without an account stand alone).
    probs = stage_probs(sf) if opps else {}
    ren = {}

    def entry(key, acct_name, owner):
        if key not in ren:
            ren[key] = {"key": key, "account": acct_name or "(no account)", "owner": owner,
                        "opps": [], "contracts": [], "dates": [], "signals": []}
        return ren[key]

    for o in opps:
        key = o.get("AccountId") or f"opp:{o['Id']}"
        r = entry(key, soql_get(o, "Account.Name", None) or o.get("Name"), soql_get(o, "Owner.Name"))
        r["opps"].append(o)
        d = to_date(o.get("CloseDate"))
        if d:
            r["dates"].append(d)
    for c in contracts:
        key = c.get("AccountId") or f"con:{c['Id']}"
        r = entry(key, soql_get(c, "Account.Name", None), soql_get(c, "Owner.Name"))
        r["contracts"].append(c)
        d = to_date(c.get("EndDate"))
        if d:
            r["dates"].append(d)
    acct_ids = [k for k in ren if not k.startswith(("opp:", "con:"))]

    # 4. Account health inputs, chunked by AccountId.
    acct_info, cases_by_acct, prior_won = {}, defaultdict(list), {}
    if acct_ids:
        for ch in chunks(acct_ids):
            try:
                for a in sf.soql(f"SELECT Id, Name, LastActivityDate, Owner.Name FROM Account "
                                 f"WHERE Id IN ({in_list(ch)})"):
                    acct_info[a["Id"]] = a
            except Exception as e:
                notes.append(f"Account lookup failed ({str(e).splitlines()[0]}) — no last-activity signal.")
                break

        have_case = available_fields(sf, "Case")
        if "AccountId" in have_case:
            fields = selectable(CASE_FIELDS, have_case)
            if "IsEscalated" not in have_case:
                notes.append("Case.IsEscalated not available — escalation signal skipped.")
            since = sf.soql_lit(now - dt.timedelta(days=2 * args.days))
            for ch in chunks(acct_ids):
                try:
                    for c in sf.soql(f"SELECT {', '.join(fields)} FROM Case WHERE AccountId IN ({in_list(ch)}) "
                                     f"AND (IsClosed = false OR CreatedDate >= {since})"):
                        cases_by_acct[c["AccountId"]].append(c)
                except Exception as e:
                    notes.append(f"Case query failed ({str(e).splitlines()[0]}) — case signals skipped.")
                    have_case = set()
                    break
        else:
            notes.append("Case object not available — case signals skipped.")
            have_case = set()

        if use_opps:
            for ch in chunks(acct_ids):
                try:
                    for w in sf.soql(f"SELECT Id, AccountId, Amount, CloseDate FROM Opportunity "
                                     f"WHERE IsWon = true AND Type LIKE '{soql_str(args.renewal_type)}' "
                                     f"AND AccountId IN ({in_list(ch)}) AND CloseDate < {today.isoformat()} "
                                     f"ORDER BY CloseDate DESC"):
                        prior_won.setdefault(w["AccountId"], w)  # newest first → keep first seen
                except Exception as e:
                    notes.append(f"Prior-renewal lookup failed ({str(e).splitlines()[0]}) — no amount trend.")
                    break
    else:
        have_case = set()

    # 5. Score each renewal.
    cut_last = now - dt.timedelta(days=args.days)
    cut_prior = now - dt.timedelta(days=2 * args.days)
    for key, r in ren.items():
        sig = r["signals"]
        r["renew"] = min(r["dates"]) if r["dates"] else None
        r["days"] = (r["renew"] - today).days if r["renew"] else None
        amts = [o.get("Amount") for o in r["opps"] if isinstance(o.get("Amount"), (int, float))]
        r["amount"] = sum(amts) if amts else None
        r["source"] = "+".join(x for x, v in (("Opp", r["opps"]), ("Contract", r["contracts"])) if v)

        # Renewal-opp stage vs days to close (earliest-closing opp drives it).
        r["stage"] = None
        if r["opps"]:
            o = min(r["opps"], key=lambda x: x.get("CloseDate") or "9999")
            p = o.get("Probability")
            if p is None:
                p = probs.get(o.get("StageName"), 0)
            r["stage"] = f"{o.get('StageName') or '—'} ({p:.0f}%)"
            dtc = (to_date(o.get("CloseDate")) - today).days if to_date(o.get("CloseDate")) else None
            if dtc is not None and dtc < 0:
                sig.append((3, f"renewal opp {-dtc}d past close date, still open ({o.get('StageName')})"))
            elif dtc is not None:
                for lim, need in STAGE_LAG:
                    if dtc <= lim and (p or 0) < need:
                        sig.append((3, f"stage lag: {o.get('StageName')} ({p:.0f}%) with {dtc}d to close"))
                        break
        elif use_opps and r["contracts"]:
            sig.append((2, "contract ending with no open renewal opportunity"))

        # Cases: open, high-priority / escalated, and volume trend.
        cs = cases_by_acct.get(key, [])
        open_cs = [c for c in cs if not c.get("IsClosed")]
        r["open"] = len(open_cs)
        r["hi"] = sum(1 for c in open_cs if str(c.get("Priority") or "").lower() in HIGH_PRIORITY)
        r["esc"] = sum(1 for c in open_cs if c.get("IsEscalated"))
        r["c_last"] = r["c_prior"] = 0
        for c in cs:
            cd = parse_sf_dt(c.get("CreatedDate"))
            if cd and cd >= cut_last:
                r["c_last"] += 1
            elif cd and cd >= cut_prior:
                r["c_prior"] += 1
        if have_case:
            if r["esc"]:
                sig.append((3, f"{r['esc']} escalated open case(s)"))
            if r["hi"]:
                sig.append((2 + (r["hi"] >= 3), f"{r['hi']} high-priority open case(s)"))
            if r["open"] >= 5:
                sig.append((1, f"{r['open']} open cases"))
            if r["c_last"] >= 3 and r["c_last"] >= 1.5 * max(r["c_prior"], 1):
                sig.append((2, f"case volume ▲ {r['c_last']} vs {r['c_prior']} "
                               f"(last {args.days}d vs prior)"))

        # Days since last activity on the account.
        r["last_act"] = None
        a = acct_info.get(key)
        if a is not None:
            la = to_date(a.get("LastActivityDate"))
            r["last_act"] = (today - la).days if la else None
            if la is None:
                sig.append((3, "no logged activity on the account"))
            elif r["last_act"] >= 2 * args.stale_days:
                sig.append((3, f"no account activity in {r['last_act']}d"))
            elif r["last_act"] >= args.stale_days:
                sig.append((2, f"no account activity in {r['last_act']}d"))

        # Amount vs the prior closed-won renewal.
        r["prior_amt"] = None
        pw = prior_won.get(key)
        if pw and isinstance(pw.get("Amount"), (int, float)):
            r["prior_amt"] = pw["Amount"]
            if r["amount"] is not None and pw["Amount"] > 0 and r["amount"] < 0.9 * pw["Amount"]:
                pct = (r["amount"] - pw["Amount"]) / pw["Amount"] * 100
                sig.append((2, f"renewal {money(r['amount'])} vs {money(pw['Amount'])} prior ({pct:+.0f}%)"))

        r["score"] = sum(p for p, _ in sig)

    rows = sorted(ren.values(), key=lambda r: (r["renew"] or dt.date.max, -r["score"]))
    at_risk = sorted([r for r in rows if r["score"] >= args.risk_score],
                     key=lambda r: (-r["score"], r["days"] if r["days"] is not None else 9999))
    urgent = [r for r in at_risk if r["days"] is not None and r["days"] <= args.fail_within]
    total_amt = sum(r["amount"] or 0 for r in rows)
    risk_amt = sum(r["amount"] or 0 for r in at_risk)

    L = [f"# Salesforce renewal watch — {org_label}",
         f"_Next {args.horizon_days}d (through {end}) · generated {now:%Y-%m-%d %H:%M UTC} · "
         f"API v{sf.version} · sources: "
         + (", ".join(x for x, ok in (("renewal opps", use_opps), ("contracts", use_contracts)) if ok) or "none")
         + (f" · owner ~ {args.owner}" if args.owner else "") + "_\n"]
    banner = "⚠️  Needs attention" if urgent else "✅  All clear"
    L.append(f"**{banner}** — {len(urgent)} at-risk renewal(s) within {args.fail_within}d; "
             f"{len(at_risk)} at-risk overall.")
    L.append(f"\n{len(rows)} renewal(s) in window · renewal-opp value {money(total_amt)} · "
             f"at-risk value **{money(risk_amt)}** ({risk_amt / total_amt * 100 if total_amt else 0:.0f}%).")
    for n in notes:
        L.append(f"- _{n}_")
    L.append("")

    if not rows:
        L.append("_No renewals found in the window._")

    if at_risk:
        L.append(f"## ⚠️ At-risk renewals (score ≥ {args.risk_score}, ranked)\n")
        L.append("| # | Account | Renews | Days | Owner | Amount | Score | Signals |")
        L.append("|---:|---|---|---:|---|---:|---:|---|")
        for i, r in enumerate(at_risk[: args.list_rows], 1):
            why = "; ".join(t for _, t in sorted(r["signals"], key=lambda s: -s[0]))
            L.append(f"| {i} | {sanitize(r['account'], 40)} | {r['renew'] or '—'} | "
                     f"{r['days'] if r['days'] is not None else '—'} | {sanitize(r['owner'], 25)} | "
                     f"{money(r['amount'])} | {r['score']} | {sanitize(why, 220)} |")
        if len(at_risk) > args.list_rows:
            L.append(f"\n_+{len(at_risk) - args.list_rows} more (raise --list-rows)._")
        L.append("")

    if rows:
        by_month = defaultdict(lambda: [0, 0.0, 0])
        for r in rows:
            m = by_month[str(r["renew"])[:7] if r["renew"] else "(no date)"]
            m[0] += 1
            m[1] += r["amount"] or 0
            m[2] += r["score"] >= args.risk_score
        L.append("## By renewal month\n")
        L.append("| Month | Renewals | Opp value | At risk |")
        L.append("|---|---:|---:|---:|")
        for m in sorted(by_month):
            c, amt, rk = by_month[m]
            L.append(f"| {m} | {c} | {money(amt)} | {rk} |")
        L.append("")

        L.append("## All renewals in window (by renewal date)\n")
        L.append("| Account | Renews | Days | Source | Stage | Amount | Prior yr | Open cases | Hi / Esc "
                 f"| Cases {args.days}d (prior) | Last activity | Score |")
        L.append("|---|---|---:|---|---|---:|---:|---:|---|---|---|---:|")
        for r in rows[: args.list_rows]:
            if r["key"] not in acct_info:
                la = "—"  # no Account row (no-account opp, or lookup failed)
            else:
                la = "never" if r["last_act"] is None else f"{r['last_act']}d ago"
            flag = " ⚠️" if r["score"] >= args.risk_score else ""
            L.append(f"| {sanitize(r['account'], 40)}{flag} | {r['renew'] or '—'} | "
                     f"{r['days'] if r['days'] is not None else '—'} | {r['source']} | "
                     f"{sanitize(r['stage'] or '—', 30)} | {money(r['amount'])} | {money(r['prior_amt'])} | "
                     f"{r['open']} | {r['hi']} / {r['esc']} | {r['c_last']} ({r['c_prior']}) | {la} | "
                     f"{r['score']} |")
        if len(rows) > args.list_rows:
            L.append(f"\n_+{len(rows) - args.list_rows} more (raise --list-rows)._")
        L.append("")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Renewal watch — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and urgent:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
