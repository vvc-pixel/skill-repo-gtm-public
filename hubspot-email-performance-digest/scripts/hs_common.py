#!/usr/bin/env python3
"""Shared HubSpot CRM v3 helpers for the GTM skills.

Auth is a **private-app access token** (Bearer), read from HUBSPOT_ACCESS_TOKEN.
Create one in HubSpot: Settings → Integrations → Private Apps, with the CRM read
scopes you need (crm.objects.deals.read, ...contacts.read, ...tickets.read, etc.).

Standard library only. Read-only helpers: authenticated GET/POST, Search API
pagination, batch read (incl. property history), owners lookup, pipeline stages,
and UTC day-bucketing utilities.

Env:
  HUBSPOT_ACCESS_TOKEN   required — private-app token.
  HUBSPOT_BASE_URL       optional — defaults to https://api.hubapi.com.
"""

import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_BASE = "https://api.hubapi.com"


# -- time helpers ---------------------------------------------------------- #
def to_millis(when):
    return str(int(when.timestamp() * 1000))


def from_millis(ms):
    try:
        return dt.datetime.fromtimestamp(int(ms) / 1000.0, tz=dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def parse_hs_dt(s):
    """Parse a HubSpot timestamp — ISO 8601 string or epoch millis — to aware UTC."""
    if s is None or s == "":
        return None
    if isinstance(s, (int, float)) or (isinstance(s, str) and s.isdigit()):
        return from_millis(s)
    txt = str(s).replace("Z", "+00:00")
    try:
        d = dt.datetime.fromisoformat(txt)
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def day_key(ts):
    """UTC calendar-day ISO string from a HubSpot timestamp (ms or ISO), or None."""
    d = parse_hs_dt(ts)
    return d.astimezone(dt.timezone.utc).date().isoformat() if d else None


class HS:
    """Thin authenticated HubSpot CRM v3 client."""

    def __init__(self, base, token):
        self.base = base.rstrip("/")
        self.token = token

    @classmethod
    def connect(cls):
        token = os.environ.get("HUBSPOT_ACCESS_TOKEN")
        if not token:
            sys.exit("ERROR: HUBSPOT_ACCESS_TOKEN not set (private-app token required).")
        return cls(os.environ.get("HUBSPOT_BASE_URL", DEFAULT_BASE), token)

    # -- low level ---------------------------------------------------------- #
    def _request(self, method, path, body=None, _tries=4):
        url = path if path.startswith("http") else f"{self.base}{path}"
        if not url.lower().startswith("https://"):
            sys.exit(f"ERROR: refusing to send the access token to a non-HTTPS URL: {url.split('?')[0]}")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        # Unredirected: urllib would otherwise resend the token to any redirect target.
        req.add_unredirected_header("Authorization", f"Bearer {self.token}")
        for attempt in range(_tries):
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    return json.loads(r.read().decode("utf-8") or "{}")
            except urllib.error.HTTPError as e:
                # Back off on rate limit / transient server errors.
                if e.code in (429, 502, 503, 504) and attempt < _tries - 1:
                    wait = float(e.headers.get("Retry-After", 0)) or (1.5 * (attempt + 1))
                    time.sleep(wait)
                    continue
                detail = e.read().decode("utf-8", "replace")
                raise RuntimeError(f"HTTP {e.code} for {method} {url}\n{detail}") from None
        raise RuntimeError(f"Gave up after {_tries} attempts: {method} {url}")

    def get_json(self, path):
        return self._request("GET", path)

    def post_json(self, path, body):
        return self._request("POST", path, body)

    # -- search (paginated) ------------------------------------------------- #
    def search(self, object_type, filter_groups=None, properties=None, sorts=None,
               page=100, max_records=10000):
        """Run the CRM Search API, following paging, returning all result objects.

        filter_groups: list of {"filters":[{propertyName,operator,value}, ...]}.
        HubSpot caps search at 10,000 records total; page size max 100.
        """
        path = f"/crm/v3/objects/{object_type}/search"
        body = {"limit": min(page, 100)}
        if filter_groups:
            body["filterGroups"] = filter_groups
        if properties:
            body["properties"] = properties
        if sorts:
            body["sorts"] = sorts
        out, after = [], None
        while True:
            if after:
                body["after"] = after
            res = self.post_json(path, body)
            out.extend(res.get("results", []))
            after = (res.get("paging", {}).get("next", {}) or {}).get("after")
            if not after or len(out) >= max_records:
                break
        return out[:max_records]

    # -- batch read (incl. property history) -------------------------------- #
    def batch_read(self, object_type, ids, properties=None, properties_with_history=None):
        """Read up to any number of records by id (chunked at 100, or 50 with
        history, which lowers HubSpot's limit), optionally with per-property change history."""
        path = f"/crm/v3/objects/{object_type}/batch/read"
        out = []
        ids = list(ids)
        size = 50 if properties_with_history else 100
        for i in range(0, len(ids), size):
            chunk = ids[i:i + size]
            body = {"inputs": [{"id": str(x)} for x in chunk]}
            if properties:
                body["properties"] = properties
            if properties_with_history:
                body["propertiesWithHistory"] = properties_with_history
            out.extend(self.post_json(path, body).get("results", []))
        return out

    # -- reference data ----------------------------------------------------- #
    def owners(self):
        """Map hubspot_owner_id -> {'name':..., 'email':...} (paginated)."""
        out, after = {}, None
        while True:
            q = "/crm/v3/owners/?limit=100" + (f"&after={after}" if after else "")
            res = self.get_json(q)
            for o in res.get("results", []):
                name = " ".join(x for x in (o.get("firstName"), o.get("lastName")) if x)
                out[str(o.get("id"))] = {"name": name or o.get("email") or o.get("id"),
                                         "email": o.get("email")}
            after = (res.get("paging", {}).get("next", {}) or {}).get("after")
            if not after:
                break
        return out

    def pipeline_stages(self, object_type):
        """{pipelineId: {stageId: {'label','order','closed','won'}}} for deals/tickets."""
        res = self.get_json(f"/crm/v3/pipelines/{object_type}")
        out = {}
        for p in res.get("results", []):
            stages = {}
            for s in p.get("stages", []):
                md = s.get("metadata", {}) or {}
                stages[str(s.get("id"))] = {
                    "label": s.get("label"),
                    "order": s.get("displayOrder", 0),
                    "closed": str(md.get("isClosed")).lower() == "true",
                    "won": str(md.get("probability")) == "1.0",
                }
            out[str(p.get("id"))] = {"label": p.get("label"), "stages": stages}
        return out

    def portal_label(self):
        """Best-effort human label for the connected portal (portalId)."""
        try:
            info = self.get_json("/account-info/v3/details")
            return f"portal {info.get('portalId')}"
        except Exception:
            return "hubspot"


def owner_name(owners, owner_id, default="(unassigned)"):
    if not owner_id:
        return default
    o = owners.get(str(owner_id))
    return o["name"] if o else f"owner {owner_id}"
