#!/usr/bin/env python3
"""HubSpot marketing-ops health check: forms, lists, and contact deliverability.

A morning "is the top of the funnel plumbing still working?" report:

  1. Forms — submissions per form in the recent --days vs the prior --days
     (Form Integrations submissions API). Flags forms that **went silent** (had
     traffic, now zero) and sudden **submission drops** (> --drop-pct).
  2. Lists — current size of every list (Lists API v3 search) compared against a
     saved snapshot in a --state JSON file. Flags lists that **shrank** or **grew**
     sharply, plus **empty active (dynamic) lists**. The first run only saves the
     baseline.
  3. Deliverability — contacts that newly hard-bounced or unsubscribed in the
     window vs the prior window, from property history.

Read-only. Standard library only. Auth via HUBSPOT_ACCESS_TOKEN (see hs_common.py).
Endpoints the token can't read (missing scope / Marketing Hub tier) degrade to a
one-line note and an Incomplete banner; the rest of the report still runs.

Examples:
  python3 scripts/health.py
  python3 scripts/health.py --days 14 --drop-pct 60
  python3 scripts/health.py --state ~/.cache/gtm-skills/acme-lists.json --no-save
"""

import argparse
import datetime as dt
import json
import os
import urllib.parse
from collections import Counter

from hs_common import HS, from_millis, parse_hs_dt

DEFAULT_STATE = "~/.cache/gtm-skills/hubspot-list-sizes.json"
# Named because HubSpot documents no default; blog-comment forms are left out as noise.
FORM_TYPES = ["hubspot", "captured", "flow"]


def sanitize(s, limit=None):
    s = " ".join((str(s) if s is not None else "").split()).replace("|", "¦")
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def short_err(e):
    return str(e).splitlines()[0]


def is_forbidden(e):
    """403 = missing scope or the portal's tier doesn't include the API."""
    return "HTTP 403" in str(e)


def pct_change(cur, prior):
    return ((cur - prior) / prior * 100.0) if prior else (100.0 if cur else 0.0)


def get_paged(hs, path, params, max_items=None, key="results"):
    """GET a non-CRM endpoint that pages with `paging.next.after`."""
    out, after = [], None
    while True:
        q = dict(params)
        if after:
            q["after"] = after
        res = hs.get_json(f"{path}?{urllib.parse.urlencode(q, doseq=True)}")
        out.extend(res.get(key, []))
        after = (res.get("paging", {}).get("next", {}) or {}).get("after")
        if not after or (max_items and len(out) >= max_items):
            break
    return out[:max_items] if max_items else out


# -- forms ------------------------------------------------------------------ #
def count_submissions(hs, guid, cur_start, prior_start, cap):
    """Walk a form's submissions (newest first) back to prior_start.

    Returns (recent, prior, last_submitted_dt, capped). `capped` means we hit the
    per-form cap before reaching prior_start, so counts are lower bounds.
    """
    cur = prior = seen = 0
    last, after = None, None
    while True:
        q = {"limit": 50}
        if after:
            q["after"] = after
        res = hs.get_json(f"/form-integrations/v1/submissions/forms/{guid}?"
                          f"{urllib.parse.urlencode(q)}")
        rows = res.get("results", [])
        done = False
        for s in rows:
            seen += 1
            d = from_millis(s.get("submittedAt"))
            if d is None:
                continue
            if last is None or d > last:
                last = d
            if d >= cur_start:
                cur += 1
            elif d >= prior_start:
                prior += 1
            else:
                done = True  # newest-first: everything after this is older
                break
        after = (res.get("paging", {}).get("next", {}) or {}).get("after")
        if done or not after or not rows:
            return cur, prior, last, False
        if seen >= cap:
            return cur, prior, last, True


def check_forms(hs, args, cur_start, prior_start, notes):
    try:
        forms = get_paged(hs, "/marketing/v3/forms", {"limit": 100, "formTypes": FORM_TYPES},
                          max_items=args.max_forms)
    except Exception as e:
        notes.append(f"forms: not readable ({short_err(e)})"
                     + (" — needs the `forms` scope" if is_forbidden(e) else ""))
        return None
    forms = [f for f in forms if not f.get("archived")]
    out = []
    for f in forms:
        guid = f.get("id") or f.get("guid")
        try:
            cur, prior, last, capped = count_submissions(hs, guid, cur_start, prior_start,
                                                         args.max_submissions)
        except Exception as e:
            if is_forbidden(e):
                notes.append(f"form submissions: not readable ({short_err(e)}) — counts skipped")
                return None
            notes.append(f"form '{sanitize(f.get('name'), 40)}': submissions errored ({short_err(e)})")
            continue
        out.append({"id": guid, "name": f.get("name") or guid, "type": f.get("formType"),
                    "recent": cur, "prior": prior, "last": last, "capped": capped})
    if len(forms) >= args.max_forms:
        notes.append(f"forms: capped at --max-forms {args.max_forms}; some forms not checked")
    return out


# -- lists ------------------------------------------------------------------ #
def list_size(hs, lst, cap):
    """Size from hs_list_size; else count memberships (capped). (size, exact)."""
    ap = lst.get("additionalProperties") or {}
    for v in (ap.get("hs_list_size"), lst.get("size"), lst.get("listSize")):
        try:
            if v is not None and v != "":
                return int(float(v)), True
        except (TypeError, ValueError):
            pass
    members = get_paged(hs, f"/crm/v3/lists/{lst.get('listId')}/memberships",
                        {"limit": 250}, max_items=cap)
    return len(members), len(members) < cap


def fetch_lists(hs, cap):
    out, offset = [], 0
    while True:
        res = hs.post_json("/crm/v3/lists/search",
                           {"query": "", "count": 500, "offset": offset,
                            "additionalProperties": ["hs_list_size"]})
        out.extend(res.get("lists", []))
        if not res.get("hasMore") or not res.get("lists"):
            break
        offset = res.get("offset", offset + len(res.get("lists", [])))
    rows = []
    for lst in out:
        size, exact = list_size(hs, lst, cap)
        rows.append({"id": str(lst.get("listId")), "name": lst.get("name") or lst.get("listId"),
                     "type": (lst.get("processingType") or "?").upper(),
                     "object": lst.get("objectTypeId"), "size": size, "exact": exact})
    return rows


def load_state(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(path, state):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def compare_lists(rows, snap, args):
    """Diff current sizes against the snapshot -> (shrank, grew, gone)."""
    prev = (snap or {}).get("lists", {})
    shrank, grew = [], []
    for r in rows:
        p = prev.get(r["id"])
        if not p or not r["exact"] or not p.get("exact", True):
            continue
        old, new = p.get("size", 0), r["size"]
        if max(old, new) < args.list_min_size or old == new:
            continue
        ch = pct_change(new, old)
        if ch <= -args.list_change_pct:
            shrank.append((r, old, ch))
        elif ch >= args.list_change_pct:
            grew.append((r, old, ch))
    ids = {r["id"] for r in rows}
    gone = [(k, v) for k, v in prev.items() if k not in ids]
    shrank.sort(key=lambda x: x[2])
    grew.sort(key=lambda x: x[2], reverse=True)
    return shrank, grew, gone


# -- deliverability --------------------------------------------------------- #
def set_at(history, is_set):
    """Timestamp of the most recent transition into a 'set' value, from a
    newest-first history list (no older entry counts as a transition)."""
    for i, e in enumerate(history):
        if not is_set(e.get("value")):
            continue
        older = history[i + 1].get("value") if i + 1 < len(history) else None
        if not is_set(older):
            return parse_hs_dt(e.get("timestamp"))
        # value was already set before this entry — keep walking back
    return None


def total_of(hs, filters):
    res = hs.post_json("/crm/v3/objects/contacts/search",
                       {"filterGroups": [{"filters": filters}], "limit": 1})
    return res.get("total", 0)


def check_deliverability(hs, args, cur_start, prior_start, notes):
    since = str(int(prior_start.timestamp() * 1000))
    signals = [
        # (label, property, base filter, is_set predicate)
        ("Hard bounced", "hs_email_hard_bounce_reason_enum",
         {"propertyName": "hs_email_hard_bounce_reason_enum", "operator": "HAS_PROPERTY"},
         lambda v: v not in (None, "")),
        ("Unsubscribed (opted out of all email)", "hs_email_optout",
         {"propertyName": "hs_email_optout", "operator": "EQ", "value": "true"},
         lambda v: str(v).lower() == "true"),
    ]
    out = []
    for label, prop, base, is_set in signals:
        try:
            total = total_of(hs, [base])
        except Exception as e:
            if prop.startswith("hs_email_hard_bounce"):
                # Older portals: fall back to the bounce counter.
                prop, label = "hs_email_bounce", "Bounced (any, hs_email_bounce)"
                base = {"propertyName": "hs_email_bounce", "operator": "GT", "value": "0"}
                is_set = lambda v: str(v or "0") not in ("0", "0.0", "")  # noqa: E731
                try:
                    total = total_of(hs, [base])
                except Exception as e2:
                    notes.append(f"deliverability ({label}): not readable ({short_err(e2)})")
                    continue
            else:
                notes.append(f"deliverability ({label}): not readable ({short_err(e)})")
                continue
        # Candidates: currently set AND modified since prior_start; then confirm when
        # it was set via property history.
        cands = hs.search("contacts", filter_groups=[{"filters": [
            base, {"propertyName": "lastmodifieddate", "operator": "GTE", "value": since}]}],
            properties=[prop], max_records=args.max_contacts)
        capped = len(cands) >= args.max_contacts
        cur = prior = 0
        reasons = Counter()
        if cands:
            for r in hs.batch_read("contacts", [c["id"] for c in cands],
                                   properties=[prop], properties_with_history=[prop]):
                when = set_at((r.get("propertiesWithHistory") or {}).get(prop, []), is_set)
                if when is None or when < prior_start:
                    continue
                if when >= cur_start:
                    cur += 1
                    if prop == "hs_email_hard_bounce_reason_enum":
                        reasons[(r.get("properties") or {}).get(prop) or "(unknown)"] += 1
                else:
                    prior += 1
        out.append({"label": label, "recent": cur, "prior": prior, "total": total,
                    "capped": capped, "reasons": reasons})
    return out


def main():
    ap = argparse.ArgumentParser(description="HubSpot marketing-ops health: forms, lists, deliverability.")
    ap.add_argument("--days", type=int, default=7,
                    help="Window in days; compared against the prior equal window (default 7).")
    ap.add_argument("--areas", default="forms,lists,deliverability",
                    help="Comma list: forms,lists,deliverability (default all).")
    ap.add_argument("--drop-pct", type=float, default=50.0,
                    help="Flag a form whose submissions fell at/below -this%% vs prior window (default 50).")
    ap.add_argument("--min-prior", type=int, default=3,
                    help="Prior-window submissions needed before a form can flag silent/drop (default 3).")
    ap.add_argument("--max-forms", type=int, default=200, help="Cap forms checked (default 200).")
    ap.add_argument("--max-submissions", type=int, default=2000,
                    help="Cap submissions paged per form; capped counts are lower bounds (default 2000).")
    ap.add_argument("--state", metavar="PATH", default=DEFAULT_STATE,
                    help=f"List-size snapshot JSON (default {DEFAULT_STATE}). First run = baseline.")
    ap.add_argument("--no-save", action="store_true",
                    help="Compare against the snapshot but don't overwrite it.")
    ap.add_argument("--list-change-pct", type=float, default=30.0,
                    help="Flag a list whose size changed at/beyond ±this%% vs snapshot (default 30).")
    ap.add_argument("--list-min-size", type=int, default=50,
                    help="Ignore list changes where both sizes are below this (default 50).")
    ap.add_argument("--max-members-scan", type=int, default=10000,
                    help="Cap members counted when a list has no size property (default 10000).")
    ap.add_argument("--max-contacts", type=int, default=5000,
                    help="Cap candidate contacts per deliverability signal (default 5000).")
    ap.add_argument("--list-rows", type=int, default=25, help="Rows per detail table (default 25).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if a form went silent, a list shrank sharply, or a check was incomplete.")
    args = ap.parse_args()

    areas = [a.strip().lower() for a in args.areas.split(",") if a.strip()]
    hs = HS.connect()
    label = hs.portal_label()
    now = dt.datetime.now(dt.timezone.utc)
    cur_start = now - dt.timedelta(days=args.days)
    prior_start = now - dt.timedelta(days=2 * args.days)
    notes = []

    # -- forms
    forms = check_forms(hs, args, cur_start, prior_start, notes) if "forms" in areas else None
    silent, drops, dormant = [], [], []
    for f in forms or []:
        if f["prior"] >= args.min_prior and f["recent"] == 0:
            silent.append(f)
        elif f["prior"] >= args.min_prior and pct_change(f["recent"], f["prior"]) <= -args.drop_pct:
            drops.append(f)
        elif f["recent"] == 0 and f["prior"] == 0:
            dormant.append(f)
    silent.sort(key=lambda f: f["prior"], reverse=True)
    drops.sort(key=lambda f: pct_change(f["recent"], f["prior"]))

    # -- lists
    lists, shrank, grew, gone, empty_active, baseline_note = None, [], [], [], [], None
    state_path = os.path.expanduser(args.state)
    if "lists" in areas:
        try:
            lists = fetch_lists(hs, args.max_members_scan)
        except Exception as e:
            notes.append(f"lists: not readable ({short_err(e)})"
                         + (" — needs the `crm.lists.read` scope" if is_forbidden(e) else ""))
    if lists is not None:
        state = load_state(state_path)
        snap = (state.get("portals") or {}).get(label)
        if snap:
            shrank, grew, gone = compare_lists(lists, snap, args)
            baseline_note = f"vs snapshot from {snap.get('saved_at', '?')}"
        else:
            baseline_note = ("no prior snapshot, and --no-save means none was saved" if args.no_save else
                             "no prior snapshot — this run saved the baseline (no change flags yet)")
        empty_active = [r for r in lists if r["type"] == "DYNAMIC" and r["exact"] and r["size"] == 0]
        if not args.no_save:
            state.setdefault("portals", {})[label] = {
                "saved_at": f"{now:%Y-%m-%d %H:%M UTC}",
                "lists": {r["id"]: {"name": r["name"], "size": r["size"], "exact": r["exact"],
                                    "type": r["type"]} for r in lists}}
            try:
                save_state(state_path, state)
            except OSError as e:
                notes.append(f"list snapshot: could not save to {state_path} ({e})")

    # -- deliverability
    deliv = None
    if "deliverability" in areas:
        try:
            deliv = check_deliverability(hs, args, cur_start, prior_start, notes)
        except Exception as e:
            notes.append(f"deliverability: errored ({short_err(e)})")

    incomplete = bool(notes)  # every note is something that could not be fully checked
    fail = bool(silent or shrank or incomplete)
    needs = len(silent) + len(drops) + len(shrank) + len(grew) + len(empty_active)

    L = [f"# HubSpot form & list health — {label}",
         f"_Window: last {args.days}d vs prior {args.days}d · generated {now:%Y-%m-%d %H:%M UTC} · "
         f"areas: {', '.join(areas)}_\n"]
    banner = "⚠️  Needs attention" if needs else "⚠️  Incomplete" if incomplete else "✅  All clear"
    L.append(f"**{banner}** — {len(silent)} form(s) went silent, {len(drops)} submission drop(s), "
             f"{len(shrank)} list(s) shrank, {len(grew)} grew sharply, "
             f"{len(empty_active)} empty active list(s).")
    for n in notes:
        L.append(f"- _{n}_")
    L.append("")

    def fmt_last(d):
        return f"{d:%Y-%m-%d}" if d else "never / > window"

    if forms is not None:
        if silent:
            L.append("## ⚠️ Forms that went silent (had traffic, now zero)\n")
            L.append(f"| Form | Prior {args.days}d | Recent {args.days}d | Last submission |")
            L.append("|---|---:|---:|---|")
            for f in silent[: args.list_rows]:
                L.append(f"| {sanitize(f['name'], 60)} | {f['prior']} | 0 | {fmt_last(f['last'])} |")
            L.append("")
        if drops:
            L.append(f"## ▼ Submission drops (≤ -{args.drop_pct:.0f}%)\n")
            L.append("| Form | Recent | Prior | Δ% |")
            L.append("|---|---:|---:|---:|")
            for f in drops[: args.list_rows]:
                L.append(f"| {sanitize(f['name'], 60)} | {f['recent']} | {f['prior']} | "
                         f"{pct_change(f['recent'], f['prior']):+.0f}% |")
            L.append("")
        active = sorted([f for f in forms if f["recent"] or f["prior"]],
                        key=lambda f: (f["recent"], f["prior"]), reverse=True)
        tr, tp = sum(f["recent"] for f in forms), sum(f["prior"] for f in forms)
        L.append(f"## Form submissions ({len(forms)} form(s) · {tr} recent vs {tp} prior, "
                 f"{pct_change(tr, tp):+.0f}%)\n")
        if active:
            L.append("| Form | Recent | Prior | Δ | Last submission |")
            L.append("|---|---:|---:|---:|---|")
            for f in active[: args.list_rows]:
                cap = " (capped)" if f["capped"] else ""
                L.append(f"| {sanitize(f['name'], 60)}{cap} | {f['recent']} | {f['prior']} | "
                         f"{f['recent'] - f['prior']:+d} | {fmt_last(f['last'])} |")
            if len(active) > args.list_rows:
                L.append(f"\n_+{len(active) - args.list_rows} more (raise --list-rows)._")
        else:
            L.append("_No submissions on any form in either window._")
        if dormant:
            names = ", ".join(sanitize(f["name"], 40) for f in dormant[: args.list_rows])
            more = f" … +{len(dormant) - args.list_rows} more" if len(dormant) > args.list_rows else ""
            L.append(f"\n_Dormant (zero in both windows): {len(dormant)} — {names}{more}_")
        L.append("")

    if lists is not None:
        L.append(f"## Lists ({len(lists)} · {baseline_note})\n")
        for title, rows in (("▼ Shrank sharply", shrank), ("▲ Grew sharply", grew)):
            if not rows:
                continue
            L.append(f"**{title}** (±{args.list_change_pct:.0f}%, min size {args.list_min_size})\n")
            L.append("| List | Type | Was | Now | Δ% |")
            L.append("|---|---|---:|---:|---:|")
            for r, old, ch in rows[: args.list_rows]:
                L.append(f"| {sanitize(r['name'], 60)} | {r['type']} | {old:,} | {r['size']:,} | {ch:+.0f}% |")
            L.append("")
        if empty_active:
            L.append(f"**Empty active (dynamic) lists — {len(empty_active)}**\n")
            for r in empty_active[: args.list_rows]:
                L.append(f"- {sanitize(r['name'], 80)} (id {r['id']})")
            if len(empty_active) > args.list_rows:
                L.append(f"- _…+{len(empty_active) - args.list_rows} more_")
            L.append("")
        if gone:
            L.append(f"_{len(gone)} list(s) in the snapshot no longer exist: "
                     + ", ".join(sanitize(v.get("name"), 40) for _, v in gone[: args.list_rows]) + "_\n")
        if not (shrank or grew or empty_active or gone):
            L.append("_No sharp list-size changes and no empty active lists._\n")

    if deliv:
        L.append("## Contact deliverability\n")
        L.append(f"| Signal | Recent {args.days}d | Prior {args.days}d | Δ | Portal total |")
        L.append("|---|---:|---:|---:|---:|")
        for d in deliv:
            cap = " (capped)" if d["capped"] else ""
            L.append(f"| {d['label']}{cap} | {d['recent']:,} | {d['prior']:,} | "
                     f"{d['recent'] - d['prior']:+,d} | {d['total']:,} |")
        for d in deliv:
            if d["reasons"]:
                L.append("\n_Hard-bounce reasons (recent): "
                         + ", ".join(f"{k} {v}" for k, v in d["reasons"].most_common(8)) + "_")
        L.append("")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Form & list health — {html.escape(label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and fail:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
