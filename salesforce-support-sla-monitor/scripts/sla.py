#!/usr/bin/env python3
"""Salesforce support SLA / backlog-risk monitor (open Cases).

The morning "what's breaching or about to" check for support. Looks at open
Cases and surfaces, worst first:

  1. SLA milestone breaches  — CaseMilestone violated / past target (best-effort;
     skipped cleanly on orgs without Entitlements/Milestones configured).
  2. Escalated & still open   — IsEscalated cases not yet closed.
  3. Unassigned in a queue    — open Cases still owned by a queue (not a person)
     past the breach age — the ones nobody has picked up.
  4. Aging distribution       — every open Case bucketed by age, with the oldest
     listed, plus per-owner/queue workload.
  5. First-response gap (opt-in, --check-first-response) — oldest open Cases with
     no outbound email logged yet (a proxy for "never responded to").

Read-only (SOQL SELECTs). Standard library only. Auth via the `sf` CLI or
SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/sla.py --target-org snap-prod
  python3 scripts/sla.py --breach-hours 8 --where "Priority='High'"
  python3 scripts/sla.py --check-first-response
"""

import argparse
import datetime as dt

from sf_common import SF, parse_sf_dt, soql_get

CASE_FIELDS = ("Id, CaseNumber, Subject, Status, Priority, IsEscalated, "
               "CreatedDate, OwnerId, Owner.Name, Account.Name")
# Age buckets in hours; label + lower bound (ascending).
BUCKETS = [("< 4h", 0), ("4–24h", 4), ("1–3d", 24), ("3–7d", 72), ("> 7d", 168)]


def hours_since(rec, field="CreatedDate", now=None):
    d = parse_sf_dt(rec.get(field))
    if not d:
        return 0.0
    now = now or dt.datetime.now(dt.timezone.utc)
    return (now - d).total_seconds() / 3600.0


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


def case_row(c, now):
    owner = soql_get(c, "Owner.Name")
    tag = " (queue)" if is_queue(c.get("OwnerId")) else ""
    age = hours_since(c, now=now)
    age_txt = f"{age/24:.1f}d" if age >= 24 else f"{age:.0f}h"
    return (f"| {c.get('CaseNumber','—')} | {c.get('Priority') or '—'} | {age_txt} "
            f"| {sanitize(owner)}{tag} | {sanitize(soql_get(c,'Account.Name'))} "
            f"| {sanitize(c.get('Subject') or '(no subject)', 60)} |")


def collect_milestones(sf):
    """Best-effort open milestone violations. Returns (rows, available)."""
    try:
        ms = sf.soql(
            "SELECT Id, CaseId, Case.CaseNumber, MilestoneType.Name, IsViolated, "
            "TargetDate, Case.Priority FROM CaseMilestone WHERE IsCompleted = false")
    except Exception:
        return [], False
    now = dt.datetime.now(dt.timezone.utc)
    viol = []
    for m in ms:
        td = parse_sf_dt(m.get("TargetDate"))
        overdue = td is not None and td < now
        if m.get("IsViolated") or overdue:
            m["_overdue"] = overdue
            viol.append(m)
    return viol, True


def first_response_gap(sf, cases, cap):
    """Opt-in: of the oldest `cap` open cases, which have no outbound EmailMessage."""
    scope = cases[:cap]
    ids = [c["Id"] for c in scope]
    responded = set()
    for i in range(0, len(ids), 200):
        chunk = ids[i:i + 200]
        in_list = ", ".join(f"'{x}'" for x in chunk)
        try:
            for em in sf.soql(f"SELECT ParentId FROM EmailMessage "
                              f"WHERE Incoming = false AND ParentId IN ({in_list})"):
                responded.add(em.get("ParentId"))
        except Exception:
            return None  # EmailMessage not queryable — signal caller to skip
    return [c for c in scope if c["Id"] not in responded]


def main():
    ap = argparse.ArgumentParser(description="Salesforce support SLA / backlog-risk monitor.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--breach-hours", type=float, default=24.0,
                    help="Open cases older than this are flagged as aging/at-risk (default 24).")
    ap.add_argument("--where", default="", help="Extra SOQL filter ANDed in, e.g. \"Priority='High'\".")
    ap.add_argument("--oldest", type=int, default=15, help="Oldest open cases to list (default 15).")
    ap.add_argument("--top-owners", type=int, default=20, help="Rows in the workload table (default 20).")
    ap.add_argument("--check-first-response", action="store_true",
                    help="Also flag oldest open cases with no outbound email (a first-response proxy).")
    ap.add_argument("--first-response-cap", type=int, default=200,
                    help="How many oldest open cases to check for a first response (default 200).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if anything is breaching/at-risk (alert-only schedulers).")
    args = ap.parse_args()

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    now = dt.datetime.now(dt.timezone.utc)

    where = "IsClosed = false"
    if args.where:
        where += f" AND ({args.where})"
    cases = sf.soql(f"SELECT {CASE_FIELDS} FROM Case WHERE {where} ORDER BY CreatedDate ASC")

    aging = [c for c in cases if hours_since(c, now=now) >= args.breach_hours]
    escalated = [c for c in cases if c.get("IsEscalated")]
    unassigned = [c for c in cases if is_queue(c.get("OwnerId"))]
    unassigned_aging = [c for c in unassigned if hours_since(c, now=now) >= args.breach_hours]
    violations, ms_available = collect_milestones(sf)

    nofirst = None
    if args.check_first_response and cases:
        nofirst = first_response_gap(sf, cases, args.first_response_cap)

    needs = (len(violations) + len(escalated) + len(unassigned_aging)
             + (len(nofirst) if nofirst else 0))

    L = [f"# Salesforce support SLA monitor — {org_label}",
         f"_Generated {now:%Y-%m-%d %H:%M UTC} · API v{sf.version} · {len(cases)} open case(s) · "
         f"breach threshold {args.breach_hours:g}h_\n"]
    banner = "⚠️  Needs attention" if needs else "✅  All clear"
    L.append(f"**{banner}** — {len(violations)} SLA violation(s), {len(escalated)} escalated open, "
             f"{len(unassigned_aging)} unassigned & aging"
             + (f", {len(nofirst)} no first response" if nofirst is not None else "") + ".\n")

    # 1. SLA milestone breaches.
    if ms_available:
        if violations:
            L.append("## ⚠️ SLA milestone breaches\n")
            L.append("| Case | Priority | Milestone | State | Target (UTC) |")
            L.append("|---|---|---|---|---|")
            for m in violations[: args.oldest]:
                state = "violated" if m.get("IsViolated") else ("overdue" if m.get("_overdue") else "—")
                L.append(f"| {soql_get(m,'Case.CaseNumber')} | {soql_get(m,'Case.Priority')} "
                         f"| {soql_get(m,'MilestoneType.Name')} | {state} "
                         f"| {(m.get('TargetDate') or '—')[:16].replace('T',' ')} |")
            if len(violations) > args.oldest:
                L.append(f"\n_+{len(violations) - args.oldest} more violation(s)._")
            L.append("")
        else:
            L.append("_No open SLA milestone violations._\n")
    else:
        L.append("_SLA milestones not configured/queryable on this org — using age + queue signals "
                 "below instead._\n")

    # 2. Escalated & open.
    if escalated:
        L.append(f"## 🔺 Escalated & still open ({len(escalated)})\n")
        L.append("| Case | Priority | Age | Owner | Account | Subject |")
        L.append("|---|---|---:|---|---|---|")
        for c in sorted(escalated, key=lambda x: hours_since(x, now=now), reverse=True)[: args.oldest]:
            L.append(case_row(c, now))
        L.append("")

    # 3. Unassigned in queue, aging.
    if unassigned_aging:
        L.append(f"## 📥 Unassigned in a queue, past {args.breach_hours:g}h ({len(unassigned_aging)})\n")
        L.append("| Case | Priority | Age | Queue | Account | Subject |")
        L.append("|---|---|---:|---|---|---|")
        for c in sorted(unassigned_aging, key=lambda x: hours_since(x, now=now), reverse=True)[: args.oldest]:
            L.append(case_row(c, now))
        L.append("")

    # 4. First-response gap (opt-in).
    if args.check_first_response:
        if nofirst is None:
            L.append("_First-response check requested but EmailMessage isn't queryable — skipped._\n")
        elif nofirst:
            L.append(f"## 📭 No first response yet ({len(nofirst)}, of oldest {args.first_response_cap})\n")
            L.append("| Case | Priority | Age | Owner | Account | Subject |")
            L.append("|---|---|---:|---|---|---|")
            for c in nofirst[: args.oldest]:
                L.append(case_row(c, now))
            L.append("")
        else:
            L.append("_Every one of the oldest open cases has an outbound email logged._\n")

    # 5. Aging distribution.
    if cases:
        counts = {name: 0 for name, _ in BUCKETS}
        for c in cases:
            counts[bucket_label(hours_since(c, now=now))] += 1
        mx = max(counts.values()) or 1
        L.append("## Open backlog by age\n")
        L.append("| Age | Cases | |")
        L.append("|---|---:|---|")
        for name, _lo in BUCKETS:
            n = counts[name]
            L.append(f"| {name} | {n} | {'█' * round(20 * n / mx)} |")
        L.append("")

        L.append(f"## Oldest open cases (top {args.oldest})\n")
        L.append("| Case | Priority | Age | Owner | Account | Subject |")
        L.append("|---|---|---:|---|---|---|")
        for c in cases[: args.oldest]:  # already ascending by CreatedDate = oldest first
            L.append(case_row(c, now))
        L.append("")

        # Workload by owner/queue.
        from collections import Counter
        wl = Counter(f"{soql_get(c,'Owner.Name')}{' (queue)' if is_queue(c.get('OwnerId')) else ''}"
                     for c in cases)
        L.append("## Open workload by owner / queue\n")
        L.append("| Owner | Open cases |")
        L.append("|---|---:|")
        for owner, n in wl.most_common(args.top_owners):
            L.append(f"| {sanitize(owner)} | {n} |")
        L.append("")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Support SLA — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and needs:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
