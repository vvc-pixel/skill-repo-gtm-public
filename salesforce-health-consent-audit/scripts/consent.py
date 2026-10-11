#!/usr/bin/env python3
"""Salesforce consent / communication-preference audit (Health Cloud, Life Sciences).

Before outreach: who would we be contacting without consent, or against an
opt-out? Uses the Salesforce consent data model where present, plus the legacy
Contact/Lead opt-out checkboxes:

  * Individual             — the person-level privacy record (Contact.IndividualId),
                             incl. HasOptedOutSolicit.
  * ContactPointTypeConsent — consent per channel type (Email / Phone / SMS) and
                             DataUsePurpose, with EffectiveFrom/To + CaptureDate.
  * ContactPointConsent    — consent on a specific ContactPointEmail/Phone.
  * AuthorizationFormConsent — signed authorization forms (consent giver).
  * DataUsePurpose         — the purposes consent is captured against.
  * HasOptedOutOfEmail / DoNotCall / HasOptedOutOfFax on Contact and Lead.

Reports, for the in-scope Contacts (active in --days; optionally patient record
types only): % with no Individual link; per channel consented / expired /
opted-out / none; coverage per DataUsePurpose; authorization-form coverage and
staleness; a breakdown by owner and record type; and the critical list —
members of *active* Campaigns (Contacts and Leads) who are opted out of, or
have no current consent for, that campaign's channel.

PHI: patients appear only as salted pseudonyms (P-xxxxxx); every select list is
checked with assert_safe_fields(); name/email/phone are never selected (channel
reachability is a WHERE filter returning ids only); breakdown counts go through
small_cell().

Read-only (SOQL SELECTs + describe). Standard library only. Auth via the `sf`
CLI or SF_ACCESS_TOKEN/SF_INSTANCE_URL (see sf_common.py).

Examples:
  python3 scripts/consent.py --target-org hc-prod
  python3 scripts/consent.py --record-types Patient,PersonAccount --max-age-days 730
  python3 scripts/consent.py --channels email,sms --campaign-channel sms --fail-exit
"""

import argparse
import datetime as dt
from collections import Counter, defaultdict

from sf_common import SF, parse_sf_dt, soql_get
from phi_guard import PHI_BANNER, assert_safe_fields, pseudonym, small_cell

CHANNELS = ("email", "phone", "sms")
# ContactPointTypeConsent.ContactPointType values -> channel (lower-cased).
CPT_MAP = {"email": "email", "phone": "phone", "sms": "sms", "text": "sms", "mobile": "sms"}
# Campaign.Type keyword -> channel; anything else falls back to --campaign-channel.
CAMPAIGN_TYPE_MAP = [("email", "email"), ("sms", "sms"), ("text", "sms"), ("mobile", "sms"),
                     ("telemarketing", "phone"), ("phone", "phone"), ("call", "phone")]
# Legacy opt-out checkbox per channel (DoNotCall covers SMS too: texting is a call
# for TCPA-style purposes, and there's no standard SMS opt-out field).
LEGACY_OPTOUT = {"email": "HasOptedOutOfEmail", "phone": "DoNotCall", "sms": "DoNotCall"}
STATES = ("consented", "expired", "opted_out", "none")
STATE_LABEL = {"consented": "Consented", "expired": "Expired/stale", "opted_out": "Opted out",
               "none": "No consent record"}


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


def pct(a, b):
    return f"{100.0 * a / b:.0f}%" if b else "—"


def cell_pct(a, b):
    """Count + share, with small counts suppressed (and their % hidden with them)."""
    sc = small_cell(a)
    return f"{sc} ({pct(a, b)})" if sc == str(a) else sc


def scan(sf, sobject, have, wanted, where=""):
    """Select the visible subset of `wanted` from a consent-model object (PHI-checked)."""
    sel = [f for f in wanted if f.split(".")[0] in have or "." in f]
    assert_safe_fields(sel)
    return sf.soql(f"SELECT {', '.join(sel)} FROM {sobject}" + (f" WHERE {where}" if where else ""))


def in_chunks(sf, select, sobject, ids, extra_where="", size=200):
    out, ids = [], [i for i in ids if i]
    for i in range(0, len(ids), size):
        lst = ", ".join(f"'{x}'" for x in ids[i:i + size])
        w = f"Id IN ({lst})" + (f" AND ({extra_where})" if extra_where else "")
        out.extend(sf.soql(f"SELECT {', '.join(select)} FROM {sobject} WHERE {w}"))
    return out


def as_dt(v):
    if not v:
        return None
    d = parse_sf_dt(v)
    if d:
        return d
    try:
        return dt.datetime.strptime(v[:10], "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


class ConsentModel:
    """Everything consent-shaped, keyed by party id (Contact / Individual / person Account)."""

    def __init__(self):
        self.by_party = defaultdict(list)    # party id -> [consent dict]
        self.afc_by_party = defaultdict(list)
        self.individual = {}                 # individual id -> row
        self.purposes = {}                   # DataUsePurpose id -> name
        self.detected = []
        self.has_consent_records = False     # any CPTC/CPC row on email/phone/SMS exists
        self.has_afc = False

    def load(self, sf):
        f = describe(sf, "Individual")
        if f:
            rows = scan(sf, "Individual", f, ["Id", "HasOptedOutSolicit", "HasOptedOutProcessing", "ShouldForget"])
            self.individual = {r["Id"]: r for r in rows}
            self.detected.append(f"Individual ({len(rows)})")
        f = describe(sf, "DataUsePurpose")
        if f:
            # Purpose labels ("Marketing", "Patient support") are configuration,
            # not patient data — no assert_safe_fields on this select.
            self.purposes = {r["Id"]: r.get("Name") for r in sf.soql("SELECT Id, Name FROM DataUsePurpose")}
            self.detected.append(f"DataUsePurpose ({len(self.purposes)})")
        cfields = ["Id", "PrivacyConsentStatus", "DataUsePurposeId", "EffectiveFrom", "EffectiveTo", "CaptureDate"]
        f = describe(sf, "ContactPointTypeConsent")
        if f:
            rows = scan(sf, "ContactPointTypeConsent", f, cfields + ["PartyId", "ContactPointType"])
            n = 0
            for r in rows:
                ch = CPT_MAP.get(str(r.get("ContactPointType") or "").lower())
                if ch and r.get("PartyId"):
                    self.by_party[r["PartyId"]].append(self._norm(r, ch))
                    n += 1
            self.has_consent_records |= n > 0
            self.detected.append(f"ContactPointTypeConsent ({n} on email/phone/SMS)")
        f = describe(sf, "ContactPointConsent")
        if f:
            # Resolve the specific contact point to its owning party (Individual
            # or person Account). Address/number fields are never selected.
            cp_party = {}
            for obj, ch in (("ContactPointEmail", "email"), ("ContactPointPhone", "phone")):
                cf = describe(sf, obj)
                if not cf:
                    continue
                for r in scan(sf, obj, cf, ["Id", "ParentId", "IsSmsCapable"]):
                    chans = [ch] + (["sms"] if r.get("IsSmsCapable") else [])
                    cp_party[r["Id"]] = (r.get("ParentId"), chans)
            n = 0
            for r in scan(sf, "ContactPointConsent", f, cfields + ["ContactPointId"]):
                party, chans = cp_party.get(r.get("ContactPointId"), (None, []))
                for ch in chans:
                    if party:
                        self.by_party[party].append(self._norm(r, ch))
                        n += 1
            self.has_consent_records |= n > 0
            self.detected.append(f"ContactPointConsent ({n} resolved)")
        f = describe(sf, "AuthorizationFormConsent")
        if f:
            self.has_afc = True
            rows = scan(sf, "AuthorizationFormConsent", f, ["Id", "ConsentGiverId", "ConsentCapturedDateTime", "Status"])
            for r in rows:
                if r.get("ConsentGiverId"):
                    self.afc_by_party[r["ConsentGiverId"]].append(r)
            self.detected.append(f"AuthorizationFormConsent ({len(rows)})")

    @staticmethod
    def _norm(r, ch):
        return {"channel": ch, "status": str(r.get("PrivacyConsentStatus") or ""),
                "purpose": r.get("DataUsePurposeId"), "from": as_dt(r.get("EffectiveFrom")),
                "to": as_dt(r.get("EffectiveTo")), "captured": as_dt(r.get("CaptureDate")) or as_dt(r.get("EffectiveFrom"))}


class Evaluator:
    def __init__(self, model, now, max_age_days):
        self.m, self.now = model, now
        self.fresh_after = now - dt.timedelta(days=max_age_days) if max_age_days else None

    def parties(self, rec):
        p = {rec["Id"]}
        if rec.get("IndividualId"):
            p.add(rec["IndividualId"])
        if rec.get("IsPersonAccount") and rec.get("AccountId"):
            p.add(rec["AccountId"])
        return p

    def _effective(self, c):
        return (c["from"] is None or c["from"] <= self.now) and (c["to"] is None or c["to"] > self.now)

    def _fresh(self, c):
        return self.fresh_after is None or c["captured"] is None or c["captured"] >= self.fresh_after

    def channel_state(self, rec, ch):
        ind = self.m.individual.get(rec.get("IndividualId")) or {}
        if rec.get(LEGACY_OPTOUT[ch]) or ind.get("HasOptedOutSolicit"):
            return "opted_out"
        recs = [c for p in self.parties(rec) for c in self.m.by_party.get(p, ()) if c["channel"] == ch]
        live = [c for c in recs if self._effective(c)]
        if live:
            latest = max(live, key=lambda c: c["captured"] or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
            if latest["status"].lower() == "optout":
                return "opted_out"
        if any(c["status"].lower() == "optin" and self._fresh(c) for c in live):
            return "consented"
        if any(c["status"].lower() == "optin" for c in recs):
            return "expired"
        return "none"

    def purposes(self, rec):
        """DataUsePurpose ids with a current, fresh OptIn on any channel."""
        return {c["purpose"] for p in self.parties(rec) for c in self.m.by_party.get(p, ())
                if c["purpose"] and c["status"].lower() == "optin" and self._effective(c) and self._fresh(c)}

    def afc(self, rec):
        """'fresh' / 'stale' / None for authorization-form consent."""
        rows = [r for p in self.parties(rec) for r in self.m.afc_by_party.get(p, ())]
        if not rows:
            return None
        caps = [as_dt(r.get("ConsentCapturedDateTime")) for r in rows]
        if self.fresh_after is None or any(c is None or c >= self.fresh_after for c in caps):
            return "fresh"
        return "stale"


def campaign_channel(ctype, fallback):
    t = str(ctype or "").lower()
    for kw, ch in CAMPAIGN_TYPE_MAP:
        if kw in t:
            return ch
    return fallback


def person_fields(have, extra=()):
    sel = ["Id", "OwnerId", "Owner.Name"]
    for f in ("IndividualId", "HasOptedOutOfEmail", "DoNotCall", "HasOptedOutOfFax") + tuple(extra):
        if f in have:
            sel.append(f)
    return assert_safe_fields(sel)


def main():
    ap = argparse.ArgumentParser(description="Salesforce consent / communication-preference audit.")
    ap.add_argument("--target-org", help="sf CLI org alias/username (omit = default org).")
    ap.add_argument("--days", type=int, default=365,
                    help="A Contact is in scope if modified or active in the last N days (default 365; 0 = all).")
    ap.add_argument("--max-age-days", type=int, default=365,
                    help="Consent captured longer ago than this counts as stale (default 365; 0 = never).")
    ap.add_argument("--channels", default="email,phone,sms",
                    help="Channels to audit, comma list of email,phone,sms (default all).")
    ap.add_argument("--record-types", default="",
                    help="Only Contacts with these record types (DeveloperName), e.g. patients: \"Patient\".")
    ap.add_argument("--where", default="", help="Extra SOQL filter ANDed into the Contact query.")
    ap.add_argument("--campaign-channel", default="email", choices=list(CHANNELS),
                    help="Channel assumed for active Campaigns whose Type doesn't name one (default email).")
    ap.add_argument("--no-leads", action="store_true", help="Skip Lead campaign members.")
    ap.add_argument("--list-rows", type=int, default=50, help="Rows per detail table (default 50).")
    ap.add_argument("--api-version", help="Pin API version e.g. 63.0 (default: auto-detect latest).")
    ap.add_argument("--out", metavar="PATH", help="Also write the markdown report to PATH.")
    ap.add_argument("--html", metavar="PATH", help="Also write a dark-themed HTML report.")
    ap.add_argument("--fail-exit", action="store_true",
                    help="Exit non-zero if any opted-out/unconsented person is in an active Campaign.")
    args = ap.parse_args()

    channels = [c.strip().lower() for c in args.channels.split(",") if c.strip()]
    bad = [c for c in channels if c not in CHANNELS]
    if bad:
        raise SystemExit(f"ERROR: unknown channel(s): {', '.join(bad)}. Valid: {', '.join(CHANNELS)}")

    sf = SF.connect(target_org=args.target_org, api_version=args.api_version)
    org_label = args.target_org or sf.base.split("//")[-1].split(".")[0]
    now = dt.datetime.now(dt.timezone.utc)

    chave = describe(sf, "Contact") or {}
    if not chave:
        raise SystemExit("ERROR: Contact is not queryable for this user.")
    model = ConsentModel()
    model.load(sf)
    ev = Evaluator(model, now, args.max_age_days)

    # -- population ---------------------------------------------------------- #
    extra = ["AccountId"] + (["IsPersonAccount"] if "IsPersonAccount" in chave else [])
    csel = person_fields(chave, extra)
    has_rt = "RecordTypeId" in chave
    if has_rt:
        csel.append("RecordType.DeveloperName")
    scope = []
    if args.days:
        scope.append(f"(LastModifiedDate = LAST_N_DAYS:{args.days} OR LastActivityDate = LAST_N_DAYS:{args.days})")
    if args.record_types and has_rt:
        rts = ", ".join(f"'{r.strip()}'" for r in args.record_types.split(",") if r.strip())
        scope.append(f"RecordType.DeveloperName IN ({rts})")
    if args.where:
        scope.append(f"({args.where})")
    scope_w = " AND ".join(scope)
    contacts = sf.soql(f"SELECT {', '.join(csel)} FROM Contact" + (f" WHERE {scope_w}" if scope_w else ""))
    N = len(contacts)

    # Channel reachability: filter on Email/Phone in WHERE, return Ids only, so
    # "no consent" can be split into "has the channel, no consent" without ever
    # selecting an address or number.
    reach = {}
    reach_where = {"email": "Email != null", "phone": "(Phone != null OR MobilePhone != null)",
                   "sms": "MobilePhone != null"}
    need = {"email": ["Email"], "phone": ["Phone"], "sms": ["MobilePhone"]}
    for ch in channels:
        if all(f in chave for f in need[ch]):
            w = reach_where[ch] + (f" AND {scope_w}" if scope_w else "")
            reach[ch] = {r["Id"] for r in sf.soql(f"SELECT {', '.join(assert_safe_fields(['Id']))} "
                                                  f"FROM Contact WHERE {w}")}

    # -- per-contact evaluation ---------------------------------------------- #
    state_ct = {ch: Counter() for ch in channels}
    reach_noconsent = Counter()
    no_ind = 0
    purpose_ct = Counter()
    afc_ct = Counter()
    legacy_ct = Counter()
    grp = {"owner": defaultdict(Counter), "rtype": defaultdict(Counter)}
    for c in contacts:
        st = {ch: ev.channel_state(c, ch) for ch in channels}
        c["_state"] = st
        for ch, s in st.items():
            state_ct[ch][s] += 1
            if ch in reach and c["Id"] in reach[ch] and s in ("none", "expired"):
                reach_noconsent[ch] += 1
        if "IndividualId" in chave and not c.get("IndividualId"):
            no_ind += 1
        for p in ev.purposes(c):
            purpose_ct[p] += 1
        afc_ct[ev.afc(c)] += 1
        for f in ("HasOptedOutOfEmail", "DoNotCall", "HasOptedOutOfFax"):
            if c.get(f):
                legacy_ct[f] += 1
        keys = {"owner": soql_get(c, "Owner.Name"),
                "rtype": soql_get(c, "RecordType.DeveloperName") if has_rt else "(none)"}
        for g, k in keys.items():
            b = grp[g][k]
            b["n"] += 1
            b["no_ind"] += 1 if ("IndividualId" in chave and not c.get("IndividualId")) else 0
            b["opted_out"] += 1 if any(s == "opted_out" for s in st.values()) else 0
            b["unconsented"] += 1 if all(s in ("none", "expired") for s in st.values()) else 0

    # -- active campaigns: the critical list ---------------------------------- #
    critical, camp_info, camp_note = [], {}, ""
    try:
        camps = sf.soql("SELECT Id, Name, Type FROM Campaign WHERE IsActive = true")
    except Exception as e:
        camps, camp_note = [], f"Campaign not queryable: {str(e).splitlines()[0][:80]}"
    if camps:
        camp_info = {k["Id"]: {"name": k.get("Name"), "channel": campaign_channel(k.get("Type"), args.campaign_channel),
                               "members": 0, "opted_out": 0, "unconsented": 0} for k in camps}
        msel = assert_safe_fields(["Id", "CampaignId", "ContactId", "LeadId", "Status"])
        members = sf.soql(f"SELECT {', '.join(msel)} FROM CampaignMember WHERE Campaign.IsActive = true")
        by_id = {c["Id"]: c for c in contacts}
        missing = list({m["ContactId"] for m in members if m.get("ContactId") and m["ContactId"] not in by_id})
        for c in in_chunks(sf, csel, "Contact", missing):
            by_id[c["Id"]] = c
        leads = {}
        lhave = describe(sf, "Lead") if not args.no_leads else None
        if lhave:
            lids = list({m["LeadId"] for m in members if m.get("LeadId") and not m.get("ContactId")})
            # Converted leads come back as their Contact on the member; skip them here.
            extra_w = "IsConverted = false" if "IsConverted" in lhave else ""
            leads = {r["Id"]: r for r in in_chunks(sf, person_fields(lhave), "Lead", lids, extra_w)}
        seen = set()
        for m in members:
            pid = m.get("ContactId") or m.get("LeadId")
            rec = by_id.get(m.get("ContactId")) if m.get("ContactId") else leads.get(m.get("LeadId"))
            info = camp_info.get(m.get("CampaignId"))
            if not rec or not info or (pid, m["CampaignId"]) in seen:
                continue
            seen.add((pid, m["CampaignId"]))
            info["members"] += 1
            st = ev.channel_state(rec, info["channel"])
            # Without any consent-record objects, "no consent" is unknowable —
            # only hard opt-outs are flagged then.
            if st == "opted_out" or (model.has_consent_records and st in ("none", "expired")):
                info["opted_out" if st == "opted_out" else "unconsented"] += 1
                critical.append({"token": pseudonym(pid), "kind": "Contact" if m.get("ContactId") else "Lead",
                                 "campaign": info["name"], "channel": info["channel"], "state": st,
                                 "owner": soql_get(rec, "Owner.Name"), "status": m.get("Status")})
    critical.sort(key=lambda r: (r["state"] != "opted_out", r["campaign"] or "", r["token"]))
    crit_opt = sum(1 for r in critical if r["state"] == "opted_out")

    # -- report ---------------------------------------------------------------- #
    L = [f"# Salesforce consent audit — {org_label}",
         f"_Generated {now:%Y-%m-%d %H:%M UTC} · API v{sf.version} · {N} contact(s) in scope"
         + (f" (active {args.days}d)" if args.days else "")
         + (f" · record types {args.record_types}" if args.record_types else "")
         + f" · stale after {args.max_age_days or '∞'}d_\n",
         PHI_BANNER + "\n"]
    banner = "⚠️  Needs attention" if critical else "✅  All clear"
    L.append(f"**{banner}** — {len(critical)} active-campaign member(s) without valid consent "
             f"({crit_opt} opted out, {len(critical) - crit_opt} no/expired consent) across "
             f"{sum(1 for i in camp_info.values() if i['opted_out'] or i['unconsented'])} of "
             f"{len(camp_info)} active campaign(s).\n")
    L.append("**Detected:** " + (", ".join(model.detected) or "no consent-model objects")
             + f" · Contact.IndividualId {'yes' if 'IndividualId' in chave else 'no'}"
             + f" · legacy opt-outs {', '.join(f for f in dict.fromkeys(LEGACY_OPTOUT.values()) if f in chave) or 'none'}"
             + (f" · {camp_note}" if camp_note else "") + "\n")
    if not model.has_consent_records:
        L.append("_No ContactPointTypeConsent / ContactPointConsent records found — consent can't be positively "
                 "confirmed, so only legacy opt-outs and Individual.HasOptedOutSolicit are evaluated._\n")

    if critical:
        L.append(f"## 🔴 Active-campaign members without valid consent ({len(critical)})\n")
        L.append("| Person | Kind | Campaign | Channel | Problem | Member status | Owner |")
        L.append("|---|---|---|---|---|---|---|")
        for r in critical[: args.list_rows]:
            L.append(f"| {r['token']} | {r['kind']} | {sanitize(r['campaign'], 50)} | {r['channel']} "
                     f"| {'🔴 ' if r['state'] == 'opted_out' else '🟠 '}{STATE_LABEL[r['state']]} "
                     f"| {sanitize(r['status'])} | {sanitize(r['owner'])} |")
        if len(critical) > args.list_rows:
            L.append(f"\n_+{len(critical) - args.list_rows} more (raise --list-rows)._")
        L.append("")
    if camp_info:
        rows = sorted(camp_info.values(), key=lambda i: -(i["opted_out"] * 1000 + i["unconsented"]))
        L.append("## Active campaigns\n")
        L.append("| Campaign | Channel | Members | Opted out | No/expired consent |")
        L.append("|---|---|---:|---:|---:|")
        for i in rows[: args.list_rows]:
            L.append(f"| {sanitize(i['name'], 50)} | {i['channel']} | {small_cell(i['members'])} "
                     f"| {small_cell(i['opted_out'])} | {small_cell(i['unconsented'])} |")
        L.append("")

    if N:
        L.append("## Consent by channel\n")
        L.append("| Channel | " + " | ".join(STATE_LABEL[s] for s in STATES) + " | Reachable, no consent |")
        L.append("|---|" + "---:|" * (len(STATES) + 1))
        for ch in channels:
            rn = cell_pct(reach_noconsent[ch], N) if ch in reach else "—"
            L.append(f"| {ch} | " + " | ".join(cell_pct(state_ct[ch][s], N) for s in STATES) + f" | {rn} |")
        L.append("")
        L.append("**Identity & legacy flags:** "
                 + (f"no Individual link {cell_pct(no_ind, N)}" if "IndividualId" in chave
                    else "Contact.IndividualId not present (Data Protection & Privacy off?)")
                 + "; " + ", ".join(f"{f} {cell_pct(legacy_ct[f], N)}"
                                     for f in ("HasOptedOutOfEmail", "DoNotCall", "HasOptedOutOfFax")
                                     if f in chave) + ".\n")
        if model.purposes:
            L.append("## Coverage by DataUsePurpose (current, fresh OptIn on any channel)\n")
            L.append("| Purpose | Contacts covered | Not covered |")
            L.append("|---|---:|---:|")
            for pid, name in sorted(model.purposes.items(), key=lambda kv: -purpose_ct[kv[0]]):
                n = purpose_ct[pid]
                L.append(f"| {sanitize(name)} | {cell_pct(n, N)} | {cell_pct(N - n, N)} |")
            L.append("")
        if model.has_afc:
            L.append(f"**Authorization forms:** current {cell_pct(afc_ct['fresh'], N)}, stale "
                     f"{cell_pct(afc_ct['stale'], N)}, none {cell_pct(afc_ct[None], N)}.\n")
        for g, title in (("owner", "owner"), ("rtype", "record type")):
            if g == "rtype" and not has_rt:
                continue
            L.append(f"## By {title}\n")
            L.append(f"| {title.capitalize()} | Contacts | No Individual | Opted out (any channel) "
                     f"| No/expired consent on every channel |")
            L.append("|---|---:|---:|---:|---:|")
            rows = sorted(grp[g].items(), key=lambda kv: -(kv[1]["opted_out"] + kv[1]["unconsented"]))
            for k, b in rows[: args.list_rows]:
                L.append(f"| {sanitize(k)} | {small_cell(b['n'])} | {cell_pct(b['no_ind'], b['n'])} "
                         f"| {cell_pct(b['opted_out'], b['n'])} | {cell_pct(b['unconsented'], b['n'])} |")
            if len(rows) > args.list_rows:
                L.append(f"\n_+{len(rows) - args.list_rows} more._")
            L.append("")

    report = "\n".join(L)
    print(report)
    if args.out:
        open(args.out, "w").write(report)
    if args.html:
        import html
        open(args.html, "w").write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Consent audit — {html.escape(org_label)}</title><style>"
            "body{background:#0d1117;color:#c9d1d9;font:14px/1.55 ui-monospace,Menlo,monospace;"
            "margin:0;padding:32px;}pre{white-space:pre-wrap;word-break:break-word;}"
            "</style></head><body><pre>" + html.escape(report) + "</pre></body></html>")
    if args.fail_exit and critical:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
