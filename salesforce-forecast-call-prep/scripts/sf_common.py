#!/usr/bin/env python3
"""Shared Salesforce REST helpers for the automation monitor collectors.

Auth is assumed already connected. Resolution order:
  1. `sf org display --json` (optionally --target-org ALIAS) — preferred, the
     CLI auto-refreshes the token so a daily run never expires.
  2. SF_ACCESS_TOKEN + SF_INSTANCE_URL env vars (headless / CI fallback).

Standard library only.
"""

import datetime as dt
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request


def resolve_auth(target_org=None):
    """Return (instance_url, access_token, api_version_hint_or_None)."""
    token = os.environ.get("SF_ACCESS_TOKEN")
    instance = os.environ.get("SF_INSTANCE_URL")
    if token and instance:
        return instance.rstrip("/"), token, None

    cmd = ["sf", "org", "display", "--json"]
    if target_org:
        cmd += ["--target-org", target_org]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
    except FileNotFoundError:
        sys.exit("ERROR: `sf` CLI not found and SF_ACCESS_TOKEN/SF_INSTANCE_URL not set.")
    except subprocess.CalledProcessError as e:
        sys.exit(f"ERROR: `sf org display` failed.\n{e.stderr or e.stdout}")

    res = json.loads(out).get("result", {})
    token, instance = res.get("accessToken"), res.get("instanceUrl")
    if not token or not instance:
        sys.exit("ERROR: could not read accessToken/instanceUrl from `sf org display`.")
    return instance.rstrip("/"), token, res.get("apiVersion")


def parse_sf_dt(s):
    """Parse a Salesforce datetime (handles +0000 and Z suffixes, with/without ms)."""
    if not s:
        return None
    s = s.replace("Z", "+0000")
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return dt.datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


class SF:
    """Thin authenticated REST client."""

    def __init__(self, base, token, version):
        self.base = base
        self.token = token
        self.version = version  # e.g. "63.0"

    @classmethod
    def connect(cls, target_org=None, api_version=None):
        base, token, hint = resolve_auth(target_org)
        ver = cls._resolve_version(base, token, api_version or hint)
        return cls(base, token, ver)

    # -- low level ---------------------------------------------------------- #
    def _raw(self, path, accept="application/json"):
        url = path if path.startswith("http") else f"{self.base}{path}"
        if not url.lower().startswith("https://"):
            sys.exit(f"ERROR: refusing to send the access token to a non-HTTPS URL: {url.split('?')[0]}")
        req = urllib.request.Request(url, headers={
            "Accept": accept,
        })
        # Unredirected: urllib would otherwise resend the token to any redirect target.
        req.add_unredirected_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            raise RuntimeError(f"HTTP {e.code} for {url}\n{body}") from None

    def get_json(self, path):
        return json.loads(self._raw(path))

    def get_text(self, path, accept="text/csv"):
        return self._raw(path, accept=accept)

    @staticmethod
    def _resolve_version(base, token, hint):
        if hint:
            h = str(hint)
            return h if "." in h else f"{h}.0"
        tmp = SF(base, token, "")
        versions = tmp.get_json("/services/data/")
        return max(versions, key=lambda v: float(v["version"]))["version"]

    # -- SOQL --------------------------------------------------------------- #
    def soql(self, query):
        """Run a SOQL query, following pagination, returning all records."""
        path = f"/services/data/v{self.version}/query/?q={urllib.parse.quote(query)}"
        records = []
        while path:
            page = self.get_json(path)
            records.extend(page.get("records", []))
            nxt = page.get("nextRecordsUrl")
            path = nxt if (nxt and not page.get("done", True)) else None
        return records

    def soql_lit(self, when):
        """Format a datetime as a SOQL date-literal in UTC (e.g. 2026-06-19T15:00:00Z)."""
        return when.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def soql_get(rec, path, default="—"):
    """Safely walk dotted relationship fields, e.g. soql_get(j, 'ApexClass.Name')."""
    cur = rec
    for part in path.split("."):
        if not isinstance(cur, dict):
            return default
        cur = cur.get(part)
        if cur is None:
            return default
    return cur


def soql_str(v):
    """Escape a value for a single-quoted SOQL string literal."""
    return str(v).replace("\\", "\\\\").replace("'", "\\'")


def in_list(vals):
    """'a', 'b', ... for a SOQL IN (...) clause, each value escaped."""
    return ", ".join(f"'{soql_str(v)}'" for v in vals)


def available_fields(sf, sobject):
    """Field + relationship names the running user can see on an SObject, or None
    if describe fails. Relationship names (Owner, Account, Who) are included so
    dotted paths like Owner.Name survive selectable(); describe lists OwnerId."""
    try:
        d = sf.get_json(f"/services/data/v{sf.version}/sobjects/{sobject}/describe")
    except Exception:
        return None
    fields = d.get("fields", [])
    return ({f["name"] for f in fields}
            | {f["relationshipName"] for f in fields if f.get("relationshipName")})


def selectable(desired, have):
    """Keep plain fields that exist and dotted paths whose relationship exists.
    have=None (describe failed) keeps everything and lets the query decide."""
    if have is None:
        return list(desired)
    return [f for f in desired if f.split(".")[0] in have]
