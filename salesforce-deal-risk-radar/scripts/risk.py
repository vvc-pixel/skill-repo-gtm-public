#!/usr/bin/env python3
"""Salesforce deal-risk radar — which open deals are quietly dying?

Scores every open Opportunity on the signals that usually precede a slip or a
loss, then ranks them and groups them by owner:

  * Gone quiet     — no Task/Event activity in --stale-days (LastActivityDate).
  * Pushed         — close date pushed out --push-threshold+ times in the window
                     (OpportunityFieldHistory on CloseDate; falls back to
                     OpportunityHistory snapshots when field history isn't tracked).
  * Stuck          — time in the current stage exceeds the org's median
                     time-in-stage (computed from OpportunityHistory) × --stuck-factor.
  * Past due       — close date already in the past while the deal is still open.
  * Shrinking      — amount down from its peak in the window (field history on
                     Amount, falling back to OpportunityHistory).

Each signal adds points; the total maps to a High / Medium / Low tier. The
script never guesses *why* — you (Claude) read the reasons and say which deals
to chase, which to re-qualify, and which to clean out of the forecast.

Read-only (describe + SOQL SELECTs). Standard library only. Auth via the `sf`
CLI or SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/risk.py --target-org snap-prod
  python3 scripts/risk.py --owner "Dana Reyes" --min-amount 50000
  python3 scripts/risk.py --stale-days 21 --fail-exit
"""

import argparse
import datetime as dt
import re
from collections import defaultdict
from statistics import median

from sf_common import SF, parse_sf_dt, soql_get

# Desired Opportunity fields; intersected with what the org exposes so a trimmed
# profile (or an org without LastStageChangeDate) degrades instead of erroring.
OPP_FIELDS = ["Id", "Name", "StageName", "Amount", "CloseDate", "Probability",
              "ForecastCategoryName", "CreatedDate", "LastActivityDate",
              "LastStageChangeDate", "OwnerId", "Owner.Name", "AccountId",
              "Account.Name", "NextStep"]

# Points per signal. Tier: >= HIGH → High, >= MEDIUM → Medium, > 0 → Low.
W_PAST_DUE = 3
W_PUSHED = 2          # +1 per push beyond the threshold, capped at +2
W_STALE = 2           # +1 when silent for 2× --stale-days (or never logged)
W_STUCK = 2
W_SHRINK = 1          # +1 when the drop is >= 25%
HIGH, MEDIUM = 5, 3
MIN_SAMPLE = 5        # completed stage stints needed before a median is trusted
CHUNK = 150           # Ids per IN (...) clause, keeps the query URL well under limits


def money(v):
    return f"{v:,.0f}"


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def soql_str(s):
    return s.replace("\\", "\\\\").replace("'", "\\'")


def owner_clause(owner):
    """--owner accepts a User Id (005…) or a name fragment."""
    if re.fullmatch(r"005[A-Za-z0-9]{12}([A-Za-z0-9]{3})?", owner):
        return f"OwnerId = '{owner}'"
    return f"Owner.Name LIKE '%{soql_str(owner)}%'"


def available_fields(sf, sobject):
    """Field + relationship names the running user can see (None if describe fails)."""
    try:
        d = sf.get_json(f"/services/data/v{sf.version}/sobjects/{sobject}/describe")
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


def query_in(sf, template, ids):
    """Run a SOQL template containing `{ids}` over Id chunks; concatenate results."""
    out = []
    ids = list(ids)
    for i in range(0, len(ids), CHUNK):
        lit = ", ".join(f"'{x}'" for x in ids[i: i + CHUNK])
        out.extend(sf.soql(template.format(ids=lit)))
    return out


def to_date(v):
    """Date or datetime string → date (None if blank/unparseable)."""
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


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def short_err(e):
    return sanitize(str(e).splitlines()[0], 120)


def tier(score):
    if score >= HIGH:
        return "High"
    if score >= MEDIUM:
        return "Medium"
    return "Low" if score > 0 else None


TIER_ICON = {"High": "🔴 High", "Medium": "🟠 Med", "Low": "🟡 Low"}


def stage_medians(sf, cutoff_lit):
    """Median days per stage from completed stints in OpportunityHistory."""
    rows = sf.soql("SELECT OpportunityId, StageName, CreatedDate FROM OpportunityHistory "
                   f"WHERE CreatedDate >= {cutoff_lit}")
    per = defaultdict(list)
    for r in rows:
        per[r.get("OpportunityId")].append(r)
    stints = defaultdict(list)
    for hist in per.values():
        hist.sort(key=lambda r: r.get("CreatedDate") or "")
        cur, start = None, None
        for r in hist:
            t = parse_sf_dt(r.get("CreatedDate"))
            st = r.get("StageName")
            if t is None:
                continue
            if st != cur:
                # A stage change closes the previous stint (the first row only opens one).
                if cur is not None and start is not None:
                    stints[cur].append((t - start).total_seconds() / 86400.0)
                cur, start = st, t
    return {s: (median(v), len(v)) for s, v in stints.items() if len(v) >= MIN_SAMPLE}, \
        {s: len(v) for s, v in stints.items()}


def main():
    ap = argparse.ArgumentParser(description="Salesforce deal-risk radar: score open opps on risk signals.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--owner", help="Only this owner's deals — a User Id (005…) or a name fragment.")
    ap.add_argument("--min-amount", type=float, default=0, help="Ignore opps below this Amount (default 0).")
    ap.add_argument("--where", default="", help="Extra SOQL filter ANDed in, e.g. \"Type='New Business'\".")
    ap.add_argument("--stale-days", type=int, default=14,
                    help="No Task/Event activity in this many days = gone quiet (default 14).")
    ap.add_argument("--days", type=int, default=365,
                    help="History window for pushes, amount drops and stage medians (default 365).")
    ap.add_argument("--push-threshold", type=int, default=2,
                    help="Close-date pushes in the window that count as a signal (default 2).")
    ap.add_argument("--stuck-factor", type=float, default=1.5,
                    help="Stuck if time in stage > org median × this (default 1.5).")
    ap.add_argument("--amount-drop-pct", type=float, default=10.0,
                    help="Amount down at least this %% from its window peak = shrinking (default 10).")
    ap.add_argument("--list-rows", type=int, default=25,
                    help="Rows in the top-risk table and per owner (default 25).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if any High-risk deal exists (alert-only schedulers).")
    args = ap.parse_args()

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date()
    cutoff = now - dt.timedelta(days=args.days)
    cutoff_lit = sf.soql_lit(cutoff)
    notes = []

    # --- open opportunities ------------------------------------------------ #
    fields = selectable(OPP_FIELDS, available_fields(sf, "Opportunity"))
    where = "IsClosed = false"
    if args.owner:
        where += f" AND {owner_clause(args.owner)}"
    if args.min_amount:
        where += f" AND Amount >= {args.min_amount}"
    if args.where:
        where += f" AND ({args.where})"
    opps = sf.soql(f"SELECT {', '.join(fields)} FROM Opportunity WHERE {where}")
    ids = [o["Id"] for o in opps]

    # --- field history (CloseDate + Amount), best-effort ------------------- #
    fh = defaultdict(list)
    fh_fields = set()
    if ids:
        try:
            for r in query_in(sf, "SELECT OpportunityId, Field, OldValue, NewValue, CreatedDate "
                                  "FROM OpportunityFieldHistory WHERE Field IN ('CloseDate', 'Amount') "
                                  f"AND CreatedDate >= {cutoff_lit} AND OpportunityId IN ({{ids}})", ids):
                fh[r.get("OpportunityId")].append(r)
                fh_fields.add(r.get("Field"))
        except Exception as e:
            notes.append(f"OpportunityFieldHistory not queryable ({short_err(e)}) — using OpportunityHistory.")

    # --- OpportunityHistory for the open opps (stage entry + fallback) ------ #
    oh = defaultdict(list)
    oh_ok = True
    if ids:
        try:
            for r in query_in(sf, "SELECT OpportunityId, StageName, Amount, CloseDate, CreatedDate "
                                  "FROM OpportunityHistory WHERE OpportunityId IN ({ids})", ids):
                oh[r.get("OpportunityId")].append(r)
            for hist in oh.values():
                hist.sort(key=lambda r: r.get("CreatedDate") or "")
        except Exception as e:
            oh_ok = False
            notes.append(f"OpportunityHistory not queryable ({short_err(e)}) — "
                         "push/shrink fallback and stage entry dates unavailable.")

    close_src = "field history" if "CloseDate" in fh_fields else ("OpportunityHistory" if oh_ok else None)
    amt_src = "field history" if "Amount" in fh_fields else ("OpportunityHistory" if oh_ok else None)
    if ids and "CloseDate" not in fh_fields and oh_ok:
        notes.append("No CloseDate field-history rows (tracking likely off) — pushes derived from "
                     "OpportunityHistory snapshots.")
    if ids and "Amount" not in fh_fields and oh_ok:
        notes.append("No Amount field-history rows — amount drops derived from OpportunityHistory snapshots.")

    # --- org baseline: median time in stage -------------------------------- #
    medians, samples = {}, {}
    try:
        medians, samples = stage_medians(sf, cutoff_lit)
        if not medians:
            notes.append(f"Too little stage history in {args.days}d for medians "
                         f"(need {MIN_SAMPLE}+ completed stints per stage) — stuck signal off.")
    except Exception as e:
        notes.append(f"Stage medians unavailable ({short_err(e)}) — stuck signal off.")

    # --- score each deal --------------------------------------------------- #
    scored = []
    sig_count = defaultdict(lambda: [0, 0.0])
    for o in opps:
        oid = o["Id"]
        amt = o.get("Amount") or 0
        reasons, score = [], 0

        # Past due.
        cd = to_date(o.get("CloseDate"))
        if cd and cd < today:
            score += W_PAST_DUE
            reasons.append(f"close date {cd} passed {(today - cd).days}d ago")
            sig_count["Past due"][0] += 1
            sig_count["Past due"][1] += amt

        # Gone quiet.
        la = to_date(o.get("LastActivityDate"))
        created = to_date(o.get("CreatedDate"))
        if la is None:
            age = (today - created).days if created else None
            if age is None or age >= args.stale_days:
                score += W_STALE + 1
                reasons.append("no activity ever logged")
                sig_count["Gone quiet"][0] += 1
                sig_count["Gone quiet"][1] += amt
        else:
            quiet = (today - la).days
            if quiet >= args.stale_days:
                score += W_STALE + (1 if quiet >= 2 * args.stale_days else 0)
                reasons.append(f"no activity in {quiet}d")
                sig_count["Gone quiet"][0] += 1
                sig_count["Gone quiet"][1] += amt

        # Pushed + shrinking: field history when tracked, else consecutive snapshots.
        pushes, push_days = 0, 0
        peak = None
        if "CloseDate" in fh_fields:
            for r in fh.get(oid, []):
                if r.get("Field") != "CloseDate":
                    continue
                old, new = to_date(r.get("OldValue")), to_date(r.get("NewValue"))
                if old and new and new > old:
                    pushes += 1
                    push_days += (new - old).days
        if "Amount" in fh_fields:
            for r in fh.get(oid, []):
                if r.get("Field") == "Amount":
                    old = num(r.get("OldValue"))
                    if old is not None and (peak is None or old > peak):
                        peak = old
        hist = oh.get(oid, [])
        for prev, r in zip(hist, hist[1:]):
            if (r.get("CreatedDate") or "") < cutoff_lit[:19]:
                continue
            if "CloseDate" not in fh_fields:
                old, new = to_date(prev.get("CloseDate")), to_date(r.get("CloseDate"))
                if old and new and new > old:
                    pushes += 1
                    push_days += (new - old).days
            if "Amount" not in fh_fields:
                old = num(prev.get("Amount"))
                if old is not None and (peak is None or old > peak):
                    peak = old
        if close_src and pushes >= args.push_threshold:
            score += W_PUSHED + min(pushes - args.push_threshold, 2)
            reasons.append(f"close date pushed {pushes}× (+{push_days}d)")
            sig_count["Pushed"][0] += 1
            sig_count["Pushed"][1] += amt
        if amt_src and peak and peak > amt:
            drop = (peak - amt) / peak * 100.0
            if drop >= args.amount_drop_pct:
                score += W_SHRINK + (1 if drop >= 25 else 0)
                reasons.append(f"amount down {drop:.0f}% ({money(peak)} → {money(amt)})")
                sig_count["Shrinking"][0] += 1
                sig_count["Shrinking"][1] += amt

        # Stuck: days since entering the current stage vs the org median.
        stage = o.get("StageName")
        entered = to_date(o.get("LastStageChangeDate"))
        if entered is None and hist:
            # Walk back over the contiguous run of rows in the current stage.
            for r in reversed(hist):
                if r.get("StageName") != stage:
                    break
                entered = to_date(r.get("CreatedDate"))
        if entered is None:
            entered = created
        tis = (today - entered).days if entered else None
        med = medians.get(stage)
        if tis is not None and med and tis > med[0] * args.stuck_factor:
            score += W_STUCK
            reasons.append(f"in {stage} {tis}d (org median {med[0]:.0f}d)")
            sig_count["Stuck in stage"][0] += 1
            sig_count["Stuck in stage"][1] += amt

        t = tier(score)
        if t:
            scored.append({"o": o, "score": score, "tier": t, "reasons": reasons, "tis": tis})

    scored.sort(key=lambda x: (-x["score"], -(x["o"].get("Amount") or 0)))
    by_tier = defaultdict(lambda: [0, 0.0])
    for s in scored:
        by_tier[s["tier"]][0] += 1
        by_tier[s["tier"]][1] += s["o"].get("Amount") or 0
    n_high = by_tier["High"][0]
    open_value = sum((o.get("Amount") or 0) for o in opps)

    # --- report ------------------------------------------------------------ #
    L = [f"# Salesforce deal-risk radar — {org_label}",
         f"_Generated {now:%Y-%m-%d %H:%M UTC} · API v{sf.version} · {len(opps)} open opp(s) "
         f"({money(open_value)}) · history window {args.days}d · stale ≥ {args.stale_days}d"
         + (f" · owner ~ {sanitize(args.owner)}" if args.owner else "")
         + (f" · amount ≥ {money(args.min_amount)}" if args.min_amount else "") + "_\n"]
    banner = "⚠️  Needs attention" if n_high else "✅  All clear"
    L.append(f"**{banner}** — {n_high} high-risk deal(s) worth {money(by_tier['High'][1])} · "
             f"{by_tier['Medium'][0]} medium ({money(by_tier['Medium'][1])}) · "
             f"{by_tier['Low'][0]} low ({money(by_tier['Low'][1])}).")
    if scored:
        top = scored[0]
        L.append(f"Riskiest: **{sanitize(top['o'].get('Name'), 60)}** "
                 f"({money(top['o'].get('Amount') or 0)}, {sanitize(soql_get(top['o'], 'Owner.Name'))}) — "
                 + "; ".join(top["reasons"]) + ".")
    for n in notes:
        L.append(f"- _{n}_")
    L.append("")

    if not opps:
        L.append("_No open opportunities in scope._")
    else:
        L.append("## Signal summary\n")
        L.append("| Signal | Deals | Value | Source |")
        L.append("|---|---:|---:|---|")
        srcs = {"Past due": "CloseDate", "Gone quiet": "LastActivityDate",
                "Pushed": close_src or "unavailable", "Shrinking": amt_src or "unavailable",
                "Stuck in stage": "OpportunityHistory medians" if medians else "unavailable"}
        for sig in ("Past due", "Pushed", "Gone quiet", "Stuck in stage", "Shrinking"):
            c, v = sig_count[sig]
            L.append(f"| {sig} | {c} | {money(v)} | {srcs[sig]} |")
        L.append("")

    if scored:
        L.append(f"## Riskiest deals (top {min(args.list_rows, len(scored))} of {len(scored)})\n")
        L.append("| Risk | Score | Opportunity | Account | Owner | Amount | Stage | Close | Reasons |")
        L.append("|---|---:|---|---|---|---:|---|---|---|")
        for s in scored[: args.list_rows]:
            o = s["o"]
            L.append(f"| {TIER_ICON[s['tier']]} | {s['score']} | {sanitize(o.get('Name'), 50)} | "
                     f"{sanitize(soql_get(o, 'Account.Name'), 30)} | {sanitize(soql_get(o, 'Owner.Name'))} | "
                     f"{money(o.get('Amount') or 0)} | {sanitize(o.get('StageName'))} | "
                     f"{o.get('CloseDate') or '—'} | {sanitize('; '.join(s['reasons']))} |")
        L.append("")

        # Grouped by owner — owners with the most high-risk value first.
        per = defaultdict(list)
        for s in scored:
            per[soql_get(s["o"], "Owner.Name", "(unknown owner)")].append(s)

        def owner_key(ow):
            hi = sum((s["o"].get("Amount") or 0) for s in per[ow] if s["tier"] == "High")
            tot = sum((s["o"].get("Amount") or 0) for s in per[ow])
            return (-hi, -tot)
        L.append("## By owner\n")
        for ow in sorted(per, key=owner_key):
            rows = per[ow]
            hi = [s for s in rows if s["tier"] == "High"]
            at_risk = sum((s["o"].get("Amount") or 0) for s in rows)
            L.append(f"### {sanitize(ow)} — {len(hi)} high · {len(rows)} flagged · {money(at_risk)} at risk\n")
            L.append("| Risk | Score | Opportunity | Amount | Stage | Close | Next step | Reasons |")
            L.append("|---|---:|---|---:|---|---|---|---|")
            for s in rows[: args.list_rows]:
                o = s["o"]
                L.append(f"| {TIER_ICON[s['tier']]} | {s['score']} | {sanitize(o.get('Name'), 50)} | "
                         f"{money(o.get('Amount') or 0)} | {sanitize(o.get('StageName'))} | "
                         f"{o.get('CloseDate') or '—'} | {sanitize(o.get('NextStep') or '—', 40)} | "
                         f"{sanitize('; '.join(s['reasons']))} |")
            if len(rows) > args.list_rows:
                L.append(f"\n_+{len(rows) - args.list_rows} more (raise --list-rows)._")
            L.append("")
    elif opps:
        L.append("_No open deal tripped a risk signal._\n")

    # Stage baseline (context for the stuck signal).
    if medians:
        L.append(f"## Org median time in stage (last {args.days}d)\n")
        L.append("| Stage | Median days | Stints |")
        L.append("|---|---:|---:|")
        for st in sorted(medians, key=lambda s: medians[s][0]):
            L.append(f"| {sanitize(st)} | {medians[st][0]:.0f} | {medians[st][1]} |")
        thin = [s for s in samples if s not in medians]
        if thin:
            L.append(f"\n_Not enough stints (< {MIN_SAMPLE}) for: {', '.join(sanitize(s) for s in thin)}._")
        L.append("")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Deal-risk radar — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and n_high:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
