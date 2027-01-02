#!/usr/bin/env python3
"""Runs every skill script on synthetic CRM data, offline. Run: python3 .shared/test_skill_evals.py

Smoke: each entry point must finish and print a report. Golden: numbers worked out
by hand. Add a golden test when you change what a skill calculates.
"""

import contextlib
import datetime as dt
import importlib.util
import io
import json
import re
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
NOW = dt.datetime.now(dt.timezone.utc)
LEAK = "Zzleak"  # planted in patient-identifying fields; must never be printed
ENTRY = [p for p in sorted(ROOT.glob("*/scripts/*.py")) if "ArgumentParser(" in p.read_text()]
ARGS = {"salesforce-account-brief": ["--account", "Account 1"],
        "hubspot-form-and-list-health": ["--no-save"]}  # never touch the real snapshot in ~/.cache
PREFIX = {"Account": "001", "Contact": "003", "Opportunity": "006", "Lead": "00Q",
          "Case": "500", "Campaign": "701", "User": "005", "Owner": "005", "RecordType": "012"}
FIELDS = ["Id", "Name", "OwnerId", "AccountId", "ContactId", "CaseNumber", "Status", "Priority",
          "Subject", "Description", "CreatedDate", "LastModifiedDate", "LastActivityDate", "ActivityDate",
          "Type", "Amount", "CloseDate", "StageName", "IsClosed", "Industry", "Email", "Phone",
          "HasOptedOutOfEmail", "DoNotCall", "RecordTypeId", "StartDate", "EndDate", "CampaignId"]


def days_ago(n):
    return (NOW - dt.timedelta(days=n)).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


def value(obj, field, i):
    """A plausible value for a field, chosen by its name."""
    leaf = field.split(".")[-1]
    low = leaf.lower()
    if leaf == "Id":
        parent = field.split(".")[-2] if "." in field else obj
        return f"{PREFIX.get(parent, 'a00')}00000000000{i}AAA"
    if low.endswith("id"):
        return f"{PREFIX.get(leaf[:-2], 'a00')}00000000000{i}AAA"
    if low in ("subject", "description", "email", "phone", "birthdate", "firstname", "lastname"):
        return f"John {LEAK} had an allergic reaction, john.{LEAK}@example.com"
    if low in ("enddate", "closedate"):
        return (NOW + dt.timedelta(days=10 * i)).date().isoformat()
    if low in ("activitydate", "startdate"):
        return (NOW - dt.timedelta(days=i)).date().isoformat()
    if "date" in low or low.endswith("time"):
        return days_ago(i)
    if low.startswith(("is", "has", "donot")):
        return i % 2 == 0
    if any(w in low for w in ("amount", "revenue", "count", "probability", "cost", "order", "number", "size")):
        return 10 * i
    return f"{leaf} {i}"


def fake_sf(path):
    path = path.split("/services/data/", 1)[-1]
    if "/query" in path:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["q"][0]
        cols, obj = re.match(r"\s*SELECT\s+(.*?)\s+FROM\s+(\w+)", q, re.S | re.I).groups()
        rows = []
        for i in range(1, 4):
            row = {}
            for col in re.split(r",\s*(?![^()]*\))", cols):
                name, _, alias = col.strip().partition(" ")
                if "(" in name:
                    row[alias or "expr0"] = i
                    continue
                cur, parts = row, name.split(".")
                for p in parts[:-1]:
                    cur = cur.setdefault(p, {})
                cur[parts[-1]] = value(obj, name, i)
            rows.append(row)
        return {"totalSize": 3, "done": True, "records": rows}
    if path.endswith("/describe"):
        return {"queryable": True, "fields": [
            {"name": f, "label": f, "type": "string", "referenceTo": [],
             "relationshipName": f[:-2] if f.endswith("Id") and f != "Id" else None} for f in FIELDS]}
    if "/limits" in path:
        return {"DailyApiRequests": {"Max": 1000, "Remaining": 50}}
    return {"sobjects": [{"name": "Gong__Gong_Call__c", "queryable": True}], "records": []}


def hs_date(n):
    return (NOW - dt.timedelta(days=n)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def hs_value(prop, i):
    if "date" in prop or "timestamp" in prop:
        return hs_date(i)
    if prop == "hubspot_owner_id":
        return "1"
    if prop.endswith(("stage", "status")):
        return "closedlost" if i % 2 else "open"
    if prop in ("amount", "annualrevenue", "numberofemployees"):
        return str(100 * i)
    return f"{prop} {i}"


def fake_hs(_self, method, path, body=None, **_):
    if "/owners" in path:
        return {"results": [{"id": "1", "firstName": "Rep", "lastName": "One"}]}
    if "/pipelines/" in path:
        return {"results": [{"id": "default", "label": "Main", "stages": [
            {"id": "open", "label": "Open", "displayOrder": 0, "metadata": {"probability": "0.2", "isClosed": "false"}},
            {"id": "closedlost", "label": "Lost", "displayOrder": 1,
             "metadata": {"probability": "0.0", "isClosed": "true"}}]}]}
    if method == "POST" and "/objects/" in path:
        body = body or {}
        if "inputs" in body:
            hist = body.get("propertiesWithHistory", [])
            return {"results": [
                {"id": x["id"], "properties": {p: hs_value(p, int(x["id"])) for p in body.get("properties", [])},
                 "propertiesWithHistory": {p: [{"value": hs_value(p, int(x["id"])), "timestamp": hs_date(int(x["id"]))}]
                                           for p in hist}} for x in body["inputs"]]}
        return {"total": 3, "results": [
            {"id": str(i), "properties": {p: hs_value(p, i) for p in body.get("properties", [])}} for i in range(1, 4)]}
    if path.startswith("/crm/v4/associations/"):
        return {"results": [{"from": {"id": x["id"]}, "to": [{"toObjectId": int(x["id"])}]} for x in body["inputs"]]}
    return {"results": [], "portalId": 1}


def run(entry, args=(), sf=fake_sf, hs=fake_hs):
    """Run an entry point's main() against the fakes; return what it printed."""
    scripts = str(entry.parent)
    local = [p.stem for p in entry.parent.glob("*.py")]
    out = io.StringIO()
    env = {"SF_ACCESS_TOKEN": "test", "SF_INSTANCE_URL": "https://example.test", "HUBSPOT_ACCESS_TOKEN": "test"}
    try:
        with mock.patch.object(sys, "path", [scripts] + sys.path), \
                mock.patch.object(sys, "argv", [str(entry), *args]), \
                mock.patch.dict("os.environ", env), \
                mock.patch("urllib.request.urlopen", side_effect=AssertionError("network call")):
            spec = importlib.util.spec_from_file_location("entry", entry)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if "sf_common" in sys.modules:
                cls = sys.modules["sf_common"].SF
                cls._resolve_version = staticmethod(lambda *_: "63.0")
                cls._raw = lambda _self, path, accept="": json.dumps(sf(path))
            if "hs_common" in sys.modules:
                sys.modules["hs_common"].HS._request = hs
            with contextlib.redirect_stdout(out):
                mod.main()
    finally:
        for name in local:
            sys.modules.pop(name, None)
    return out.getvalue()


class SkillEvals(unittest.TestCase):
    def test_smoke_every_skill(self):
        skills = {p.parent.name for p in ROOT.glob("*/SKILL.md")}
        self.assertEqual({p.parent.parent.name for p in ENTRY}, skills, "a skill has no entry point")
        for entry in ENTRY:
            skill = entry.parent.parent.name
            with self.subTest(skill=skill):
                try:
                    report = run(entry, ARGS.get(skill, []))
                except SystemExit as e:
                    self.fail(f"exited early: {e}")
                self.assertIn("# ", report)
                if (entry.parent / "phi_guard.py").exists():
                    self.assertNotIn(LEAK, report)

    def test_golden_pipeline_snapshot(self):
        # Three opps of 10, 20 and 30: total 60, average 20, 60 / 20 target = 3x.
        out = run(ROOT / "salesforce-pipeline-snapshot/scripts/pipeline.py", ["--target", "20"])
        self.assertIn("**Open pipeline: 60** · weighted **60** · avg deal 20 · 3 open.", out)
        self.assertIn("**Coverage 3.00×**", out)

    def test_golden_lost_deals(self):
        # This period 100 + 300, prior period 200: +100%, and one of two has no reason.
        deals = [(1, 100, 10, "Price"), (2, 300, 20, ""), (3, 200, 100, "Price")]

        def hs(self_, method, path, body=None, **kw):
            if path.endswith("/deals/search"):
                return {"results": [{"id": str(i), "properties": {
                    "dealname": f"Deal {i}", "amount": str(amt), "closedate": hs_date(ago),
                    "createdate": hs_date(ago + 30), "dealstage": "closedlost", "closed_lost_reason": why}}
                    for i, amt, ago, why in deals]}
            return fake_hs(self_, method, path, body, **kw)

        out = run(ROOT / "hubspot-lost-deal-patterns/scripts/lost.py", hs=hs)
        self.assertIn("Loss spike", out)
        self.assertIn("**400** vs 200 prior (▲ +100%); 2 deal(s) vs 1 (+100%)", out)
        self.assertIn("1 of 2 lost deal(s) (50%) have no lost reason", out)

    def test_golden_gong(self):
        # Yesterday 3600s + 1800s + no duration = 1:30 over 3 calls, 1 tied to a deal (33%).
        # The day before: one 1200s call just after midnight, so 3 vs 1 is +200%.
        def at(ago, time):
            return f"{(NOW - dt.timedelta(days=ago)).date()}T{time}:00.000+0000"

        def call(when, length, owner, opp=None):
            return {"Id": "a00000000000001AAA", "Name": "Demo", "Gong__Started__c": when, "Gong__Pricing__c": 60,
                    "Gong__Length__c": length, "Gong__Opp__c": opp, "Owner": owner and {"Name": owner}}

        def sf(rows, label):
            def fake(path):
                if path.endswith("/describe"):
                    return {"fields": [{"name": n, "label": lab, "type": t} for n, lab, t in (
                        ("OwnerId", "Owner ID", "reference"), ("Name", "Name", "string"),
                        ("Gong__Pricing__c", "Pricing Duration", "double"), ("Gong__Length__c", label, "double"),
                        ("Gong__Started__c", "Started", "datetime"),
                        ("Gong__Opp__c", "Primary Opportunity", "reference"))]}
                if "/query" in path:
                    since = re.search(r">= ([\dT:-]+)", urllib.parse.unquote(path)).group(1)
                    return {"done": True, "records": [r for r in rows if r["Gong__Started__c"] >= since]}
                return fake_sf(path)
            return fake

        entry = ROOT / "gong-conversation-insights/scripts/gong.py"
        recent = [call(at(1, "15:00"), 3600, "Rep One", "006000000000001AAA"),
                  call(at(1, "14:00"), 1800, "Rep Two"), call(at(1, "13:00"), None, None)]
        out = run(entry, sf=sf(recent + [call(at(2, "00:00"), 1200, "Rep One")], "Duration (Sec.)"))
        self.assertIn("**▲ +200%** day over day — 3 call(s)", out)
        self.assertIn("| 3 | 1:30 |", out)
        self.assertIn("| 1 | 20m |", out)
        self.assertIn("| Rep One | 1 | 1:00 |", out)
        self.assertIn("| (unknown) | 1 | 0m |", out)
        self.assertIn("1/3 recent-day call(s) (33%)", out)

        # Nothing to compare with: a count, not a percentage. The label sets the unit to minutes.
        out = run(entry, sf=sf([call(at(1, "15:00"), 45, "Rep One")], "Duration (Min.)"))
        self.assertIn("**1 call(s) on ", out)
        self.assertNotIn("day over day —", out)
        self.assertIn("| Rep One | 1 | 45m |", out)

    def test_golden_hubspot_activity(self):
        # Yesterday 2 (Rep One), the day before 4: one at midnight, two by Rep Two, one with no owner.
        # 2 vs 4 is -50%. Rep Two went dark; the ownerless task is not a rep, so it did not.
        def at(ago, time):
            return f"{(NOW - dt.timedelta(days=ago)).date()}T{time}:00.000Z"

        recent = [("calls", at(1, "15:00"), "1"), ("emails", at(1, "14:00"), "1")]
        prior = [("calls", at(2, "00:00"), "1"), ("meetings", at(2, "10:00"), "2"),
                 ("meetings", at(2, "11:00"), "2"), ("tasks", at(2, "12:00"), None)]

        def hs(rows):
            def fake(self_, method, path, body=None, **kw):
                if "/owners" in path:
                    return {"results": [{"id": "1", "firstName": "Rep", "lastName": "One"},
                                        {"id": "2", "firstName": "Rep", "lastName": "Two"}]}
                if path.endswith("/search"):
                    f = body["filterGroups"][0]["filters"][0]
                    self.assertEqual(f["propertyName"], "hs_createdate")
                    until = body["filterGroups"][0]["filters"][1]  # a task due next week is not recent activity
                    self.assertEqual((until["propertyName"], until["operator"]), ("hs_createdate", "LTE"))
                    self.assertLess(abs(int(until["value"]) / 1000 - dt.datetime.now().timestamp()), 60)
                    since = dt.datetime.fromtimestamp(int(f["value"]) / 1000, dt.timezone.utc)
                    return {"results": [{"id": "1", "properties": {"hs_createdate": when, "hubspot_owner_id": owner}}
                                        for kind, when, owner in rows
                                        if f"/{kind}/" in path and when >= f"{since:%Y-%m-%dT%H:%M:%S}"]}
                return fake_hs(self_, method, path, body, **kw)
            return fake

        entry = ROOT / "hubspot-activity-monitor/scripts/engagements.py"
        out = run(entry, hs=hs(recent + prior))
        self.assertIn("1 rep(s) went dark, team volume -50% (drop)", out)
        self.assertIn("**▼ -50%** day over day — 2 engagement(s)", out)
        self.assertIn("| Rep Two ⚠️ | 0 | 2 | -2 |", out)
        self.assertIn("| (unassigned) | 0 | 1 | -1 |", out)
        self.assertIn("| Rep One | 2 | 1 | +1 |", out)
        self.assertIn("| meeting | 0 | 2 | -2 |", out)

        # Rep Two's only recent record is a customer's reply, so Rep Two is still dark and the count stays 2.
        def with_reply(self_, method, path, body=None, **kw):
            res = hs(recent + prior)(self_, method, path, body, **kw)
            if path.endswith("/emails/search"):
                self.assertIn("hs_email_direction", body["properties"])
                res["results"].append({"id": "9", "properties": {
                    "hs_createdate": at(1, "16:00"), "hubspot_owner_id": "2", "hs_email_direction": "INCOMING_EMAIL"}})
            return res
        out = run(entry, hs=with_reply)
        self.assertIn("| Rep Two ⚠️ | 0 | 2 | -2 |", out)
        self.assertIn("**▼ -50%** day over day — 2 engagement(s)", out)

        # Meetings refused: 2 calls and emails vs 1 call and 1 task is flat, but nobody can be cleared or called dark.
        def no_meetings(self_, method, path, body=None, **kw):
            if "/meetings/" in path:
                raise RuntimeError("HTTP 403")
            return hs(recent + prior)(self_, method, path, body, **kw)
        out = run(entry, hs=no_meetings)
        self.assertIn("Incomplete** — went-dark check skipped.", out)
        self.assertNotIn("All clear", out)
        with self.assertRaises(SystemExit):
            run(entry, ["--fail-exit"], hs=no_meetings)

        # Nothing to compare with: a count, not a percentage.
        out = run(entry, hs=hs(recent))
        self.assertIn("**2 engagement(s) on ", out)
        self.assertNotIn("day over day —", out)

        # Every search refused: an error, never "all clear".
        def refused(self_, method, path, body=None, **kw):
            if path.endswith("/search"):
                raise RuntimeError("HTTP 403")
            return fake_hs(self_, method, path, body, **kw)
        with self.assertRaisesRegex(SystemExit, "no activity could be read"):
            run(entry, hs=refused)

    def test_golden_hubspot_data_hygiene(self):
        # Deal 1 closes today, so it is not past due. Deal 2 is past due, has no amount and was last
        # touched 40 days ago. Deal 3 has no activity and no owner. Deal 4 is closed, so it never counts.
        # Contact 2 has only a mobile number, so it lacks an email but can still be reached.
        today = f"{NOW.date()}T00:00:00.000Z"
        data = {"deals": [
            {"dealname": "Deal 1", "hs_is_closed": "false", "closedate": today, "amount": "0",
             "notes_last_updated": hs_date(1), "hubspot_owner_id": "1"},
            {"dealname": "Deal 2", "hs_is_closed": "false", "closedate": hs_date(1),
             "notes_last_updated": hs_date(40), "hubspot_owner_id": "1"},
            {"dealname": "Deal 3", "hs_is_closed": "false", "closedate": hs_date(-9), "amount": "50"},
            {"dealname": "Deal 4", "hs_is_closed": "true", "closedate": hs_date(90)}],
            "contacts": [{"firstname": "Ann", "hubspot_owner_id": "1"},
                         {"firstname": "Bob", "mobilephone": "555-0100", "hubspot_owner_id": "1"}],
            "companies": [{"name": "Acme", "domain": "example.com", "industry": "RETAIL", "hubspot_owner_id": "1"}]}

        def match(row, f):
            have = row.get(f["propertyName"])
            if f["operator"] == "NOT_HAS_PROPERTY":
                return have is None
            if f["operator"] == "EQ":
                return have == f["value"]
            self.assertEqual(f["operator"], "LT")
            limit = dt.datetime.fromtimestamp(int(f["value"]) / 1000, dt.timezone.utc)
            return have is not None and have < f"{limit:%Y-%m-%dT%H:%M:%S}.000Z"

        def hs(broken=()):
            def fake(self_, method, path, body=None, **kw):
                if not path.endswith("/search"):
                    return fake_hs(self_, method, path, body, **kw)
                kind = path.split("/")[-2]
                if kind in broken:
                    raise RuntimeError("HTTP 403")
                hits = [{"id": str(i), "properties": r} for i, r in enumerate(data[kind], 1)
                        if any(all(match(r, f) for f in g["filters"]) for g in body["filterGroups"])]
                return {"total": len(hits), "results": hits[:body["limit"]]}
            return fake

        entry = ROOT / "hubspot-data-hygiene/scripts/hygiene.py"
        out = run(entry, hs=hs())
        for line in ("Open deals with a past close date — 1**", "Open deals missing Amount — 1**",
                     "Open deals with no logged activity in 30d — 2**", "Open deals with no owner — 1**",
                     "Contacts missing Email — 2**", "no Phone (uncontactable) — 1**",
                     "**⚠️  Needs attention** — 6 check(s) with offenders."):
            self.assertIn(line, out)
        self.assertNotIn("Deal 4", out)
        self.assertIn("## Companies\n\n_Clean", out)

        # An unowned contact is listed by name, or by record ID when it has none, never by email address.
        data["contacts"] = [{"firstname": "Cy", "email": "cy@example.com"}, {"email": "dee@example.com"}]
        out = run(entry, ["--areas", "contacts"], hs=hs())
        self.assertIn("Contacts with no owner — 2**", out)
        self.assertIn("- [Cy](https://app.hubspot.com/contacts/1/record/0-1/1)", out)
        self.assertIn("- [2](https://app.hubspot.com/contacts/1/record/0-1/2)", out)
        self.assertNotIn("@example.com", out)

        # An area that can't be read is never "all clear", and --fail-exit reports it.
        args = ["--areas", "contacts,companies"]
        data["contacts"] = []
        self.assertIn("All clear", run(entry, args, hs=hs()))
        out = run(entry, args, hs=hs(["contacts"]))
        self.assertIn("**⚠️  Incomplete** — 0 check(s) with offenders · not checked: Contacts.", out)
        with self.assertRaises(SystemExit) as e:
            run(entry, args + ["--fail-exit"], hs=hs(["contacts"]))
        self.assertEqual(e.exception.code, 2)
        with self.assertRaisesRegex(SystemExit, "nothing could be checked"):
            run(entry, args, hs=hs(["contacts", "companies"]))

    def test_golden_hubspot_deal_movement(self):
        # Yesterday: 1 advanced, 1 moved back, 1 lost, 1 reopened, 1 to another pipeline, 1 amount cut.
        # The day before: 1 close-date push, at midnight. Today's win is not a complete day.
        def at(ago, time="12:00"):
            return f"{(NOW - dt.timedelta(days=ago)).date()}T{time}:00.000Z"

        def stage(sid, order, prob="0.5"):
            return {"id": sid, "label": sid.title(), "displayOrder": order,
                    "metadata": {"probability": prob, "isClosed": str(prob in ("0.0", "1.0")).lower()}}

        pipes = [{"id": "default", "stages": [stage("intro", 0), stage("demo", 1), stage("quote", 2),
                                              stage("won", 3, "1.0"), stage("lost", 4, "0.0")]},
                 {"id": "partner", "stages": [stage("signup", 0)]}]
        # name: (pipeline, amount, owner, property, old, new, changed at)
        deals = {"Alpha": ("default", "1000", "1", "dealstage", "intro", "demo", at(1)),
                 "Beta": ("default", "2000", "1", "dealstage", "quote", "intro", at(1)),
                 "Gamma": ("default", None, None, "dealstage", "demo", "lost", at(1)),
                 "Delta": ("default", "300", "1", "dealstage", "lost", "demo", at(1)),
                 "Epsilon": ("partner", "400", "1", "dealstage", "demo", "signup", at(1)),
                 "Zeta": ("default", "900", "1", "dealstage", "quote", "won", at(0, "00:00")),
                 "Eta": ("default", "200", "1", "amount", "500", "200", at(1)),
                 "Theta": ("default", "50", "1", "closedate", "2030-01-31T00:00:00Z",
                           "2030-02-28T00:00:00Z", at(2, "00:00"))}
        # Idle deals, so the history read needs more than one call.
        deals.update({f"Idle {i}": ("default", "1", "1", "amount", "1", "1", at(1)) for i in range(60)})

        def hs(names):
            def fake(self_, method, path, body=None, **kw):
                if "/pipelines/" in path:
                    return {"results": pipes}
                if path.endswith("/search"):
                    return {"results": [{"id": n, "properties": {
                        "dealname": n, "pipeline": deals[n][0], "amount": deals[n][1],
                        "hubspot_owner_id": deals[n][2], "createdate": at(90)}} for n in names]}
                if path.endswith("/batch/read"):
                    self.assertLessEqual(len(body["inputs"]), 50)
                    return {"results": [{"id": x["id"], "propertiesWithHistory": {deals[x["id"]][3]: [
                        {"value": deals[x["id"]][5], "timestamp": deals[x["id"]][6]},
                        {"value": deals[x["id"]][4], "timestamp": at(60)}]}} for x in body["inputs"]]}
                return fake_hs(self_, method, path, body, **kw)
            return fake

        entry = ROOT / "hubspot-deal-movement/scripts/deals.py"
        out = run(entry, hs=hs(sorted(deals, reverse=True)))
        for line in ("**⚠️  Risk movement** — 1 regressed, 1 lost, 0 pushed out", f"Recent day **{at(1)[:10]}**",
                     "| ▲ Advanced | 1 | 0 | +1 |", "| ↩ Reopened | 1 | 0 | +1 |",
                     "| ↔ Moved (no direction) | 1 | 0 | +1 |", "| ⏳ Close pushed out | 0 | 1 | -1 |",
                     "| Alpha | Intro → Demo | 1,000 | Rep One |", "| Beta | Quote → Intro | Rep One |",
                     "| Gamma | Demo → Lost | (unassigned) |", "| Eta | 500 → 200 (-300) | Rep One |"):
            self.assertIn(line, out)
        self.assertNotIn("Zeta", out)

        # --fail-exit fires on a loss, not on a reopened deal or a pipeline change.
        with self.assertRaises(SystemExit) as e:
            run(entry, ["--fail-exit"], hs=hs(["Gamma", "Zeta"]))
        self.assertEqual(e.exception.code, 2)
        self.assertIn("No risk movement", run(entry, ["--fail-exit"], hs=hs(["Delta", "Epsilon"])))

    def test_golden_hubspot_email_digest(self):
        # name: (state, scheduled for, published at, sent, delivered, opens, clicks, bounces, unsubs, spam)
        emails = {
            # Baseline: 1,000 sent and 1,000 delivered each; click 1%, 2%, 3%, so the median is 2%.
            "Base 1": ("PUBLISHED", None, 20, 1000, 1000, 200, 10, 0, 1, 0),
            "Base 2": ("PUBLISHED", None, 30, 1000, 1000, 200, 20, 0, 1, 0),
            "Base 3": ("PUBLISHED", None, 40, 1000, 1000, 200, 30, 0, 1, 0),
            # Sent now with an old scheduled date: this week. Click 40/1000 = 4%, CTOR 40/200 = 20%.
            "Winner": ("PUBLISHED", 60, 2, 1000, 1000, 200, 40, 0, 1, 0),
            # Mostly bounced: 160/200 = 80%, though only 40 were delivered. Click 0/40.
            "Stale list": ("PUBLISHED", None, 3, 200, 40, 0, 0, 160, 0, 0),
            # Published 10 days ago but scheduled for yesterday: this week. Too small to flag.
            "Tiny test": ("SCHEDULED", 1, 10, 10, 10, 5, 5, 0, 1, 0),
            "Unsent draft": ("DRAFT", 1, None, None),
            "Next week": ("SCHEDULED", -7, 1, None),
            "Nobody enrolled": ("AUTOMATED", None, 1, 0, 0, 0, 0, 0, 0, 0)}
        keys = ("sent", "delivered", "open", "click", "bounce", "unsubscribed", "spamreport")

        def hs(rows, error=None):
            def fake(self_, method, path, body=None, **kw):
                if path.startswith("/marketing/v3/emails?"):
                    if error:
                        raise RuntimeError(error)
                    return {"results": [{
                        "id": n, "name": n, "type": "BATCH_EMAIL", "state": r[0],
                        "publishDate": None if r[1] is None else hs_date(r[1]),
                        "publishedAt": None if r[2] is None else hs_date(r[2]),
                        "stats": None if r[3] is None else {"counters": dict(zip(keys, r[3:]))}}
                        for n, r in rows.items()]}
                return fake_hs(self_, method, path, body, **kw)
            return fake

        entry = ROOT / "hubspot-email-performance-digest/scripts/email_digest.py"
        out = run(entry, hs=hs(emails))
        # This week: 1,000 + 200 + 10 sent, 1,000 + 40 + 10 delivered, 45 clicks (4.29%), 205 opens (21.95%),
        # 2 unsubs (0.19%), 160 bounces (13.22%).
        for line in ("median of 3 send(s) in the prior 83d",
                     "**⚠️  Needs attention** — 1 send(s) over unsub/bounce thresholds, "
                     "1 with unsub/bounce/spam well above median · 1 standout(s).",
                     "3 send(s) · 1,210 sent · 1,050 delivered · click 4.29% (median 2.00%) · "
                     "CTOR 21.95% · unsub 0.19% · bounce 13.22% · 0 spam report(s).",
                     "| Stale list | BATCH_EMAIL | 40 | 0.00% | — | 0.00% | 80.00% | 0 | bounce 80.00% > 2.0% |",
                     "## 🏆 Best performers (click ≥ 50% above median) (1)",
                     "| Winner | BATCH_EMAIL | 1,000 | 4.00% | 20.0% | 0.10% | 0.00% | 0 |", "| Tiny test ·small |"):
            self.assertIn(line, out)
        for text in ("Unsent draft", "Next week", "Nobody enrolled", "no readable stats"):
            self.assertNotIn(text, out)

        # Stats that can't be read are never "all clear", and --fail-exit reports them.
        missing = hs({"No stats": ("PUBLISHED", None, 2, None)})
        for fake in (missing, hs({}, error="HTTP 403")):
            out = run(entry, hs=fake)
            self.assertIn("**⚠️  Incomplete**", out)
            self.assertNotIn("No marketing emails published", out)
            with self.assertRaises(SystemExit) as e:
                run(entry, ["--fail-exit"], hs=fake)
            self.assertEqual(e.exception.code, 2)
        self.assertIn("All clear", run(entry, ["--fail-exit"], hs=hs({})))

    def test_golden_hubspot_form_and_list_health(self):
        # Form: (type, days ago of each submission, newest first).
        forms = {"Demo popup": ("flow", [8, 9, 10, 13, 20]),        # 0 vs 4: silent
                 "Newsletter": ("hubspot", [1, 2, 8, 9, 10, 11, 12]),  # 2 vs 5: -60%
                 "Contact us": ("captured", [1, 3, 5, 8, 9, 10]),   # 3 vs 3: flat
                 "Low traffic": ("hubspot", [8, 9]),                # 0 vs 2: under --min-prior
                 "Old promo": ("hubspot", [30])}                    # dormant
        before = {"Customers": 1000, "Leads": 100, "Refilled": 0, "Tiny": 10, "Steady": 500}
        after = {"Customers": 600, "Leads": 150, "Refilled": 80, "Tiny": 0, "Steady": 450}
        # Newest first. Contact 3's reason changed 3 days ago, but it first bounced 40 days ago.
        history = {"1": [("SPAM", 2)], "2": [("OTHER", 9)], "3": [("SPAM", 3), ("OTHER", 40)],
                   "4": [("true", 1), ("false", 50)]}

        def hs(sizes):
            def fake(self_, method, path, body=None, **kw):
                url = urllib.parse.urlsplit(path)
                if url.path == "/marketing/v3/forms":
                    types = urllib.parse.parse_qs(url.query).get("formTypes", ["hubspot"])
                    return {"results": [{"id": n.replace(" ", "-"), "name": n, "formType": t}
                                        for n, (t, _) in forms.items() if t in types]}
                if url.path.startswith("/form-integrations/"):
                    days = forms[url.path.rsplit("/", 1)[-1].replace("-", " ")][1]
                    return {"results": [{"submittedAt": int((NOW - dt.timedelta(days=d)).timestamp() * 1000)}
                                        for d in days]}
                if path == "/crm/v3/lists/search":
                    if sizes is None:
                        raise RuntimeError("HTTP 403")
                    return {"lists": [{"listId": n, "name": n, "processingType": "DYNAMIC",
                                       "additionalProperties": {"hs_list_size": str(v)}} for n, v in sizes.items()]}
                if path == "/crm/v3/objects/contacts/search":
                    prop = body["filterGroups"][0]["filters"][0]["propertyName"]
                    ids = ["4"] if prop == "hs_email_optout" else ["1", "2", "3"]
                    return {"total": len(ids), "results": [{"id": i, "properties": {}} for i in ids]}
                if path.startswith("/crm/v3/objects/contacts/batch/read"):
                    prop = body["properties"][0]
                    return {"results": [{"id": x["id"], "properties": {prop: history[x["id"]][0][0]},
                                         "propertiesWithHistory": {prop: [
                                             {"value": v, "timestamp": hs_date(d)} for v, d in history[x["id"]]]}}
                                        for x in body["inputs"]]}
                return fake_hs(self_, method, path, body, **kw)
            return fake

        entry = ROOT / "hubspot-form-and-list-health/scripts/health.py"
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "lists.json"
            args = ["--state", str(state)]
            out = run(entry, args + ["--no-save"], hs=hs(before))
            self.assertIn("none was saved", out)
            self.assertFalse(state.exists())
            self.assertIn("this run saved the baseline", run(entry, args, hs=hs(before)))
            out = run(entry, args, hs=hs(after))
            # 5 submissions vs 14 is -64%. Lists: 600/1000 is -40%, 150/100 is +50%, and 0 to 80 counts as +100%.
            for line in ("**⚠️  Needs attention** — 1 form(s) went silent, 1 submission drop(s), "
                         "1 list(s) shrank, 2 grew sharply, 1 empty active list(s).",
                         f"| Demo popup | 4 | 0 | {NOW - dt.timedelta(days=8):%Y-%m-%d} |",
                         "| Newsletter | 2 | 5 | -60% |",
                         "5 form(s) · 5 recent vs 14 prior, -64%",
                         "_Dormant (zero in both windows): 1 — Old promo_",
                         "| Customers | DYNAMIC | 1,000 | 600 | -40% |",
                         "| Leads | DYNAMIC | 100 | 150 | +50% |",
                         "| Refilled | DYNAMIC | 0 | 80 | +100% |",
                         "- Tiny (id Tiny)",
                         "| Hard bounced | 1 | 1 | +0 | 3 |",
                         "| Unsubscribed (opted out of all email) | 1 | 0 | +1 | 1 |",
                         "_Hard-bounce reasons (recent): SPAM 1_"):
                self.assertIn(line, out)

            # A check that can't run is never "all clear", and --fail-exit reports it.
            only = args + ["--areas", "lists"]
            self.assertIn("**⚠️  Incomplete**", run(entry, only, hs=hs(None)))
            with self.assertRaises(SystemExit) as e:
                run(entry, only + ["--fail-exit"], hs=hs(None))
            self.assertEqual(e.exception.code, 2)
            self.assertIn("All clear", run(entry, only + ["--fail-exit"], hs=hs({"Steady": 450})))


if __name__ == "__main__":
    unittest.main()
