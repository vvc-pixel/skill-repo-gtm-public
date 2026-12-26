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
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
NOW = dt.datetime.now(dt.timezone.utc)
LEAK = "Zzleak"  # planted in patient-identifying fields; must never be printed
ENTRY = [p for p in sorted(ROOT.glob("*/scripts/*.py")) if "ArgumentParser(" in p.read_text()]
ARGS = {"salesforce-account-brief": ["--account", "Account 1"]}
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


if __name__ == "__main__":
    unittest.main()
