#!/usr/bin/env python3
"""Collector: Bulk API v2 ingest + query jobs."""

import csv
import datetime as dt
import io
from collections import Counter

from sf_common import parse_sf_dt

TERMINAL_OK = "JobComplete"
IN_FLIGHT = {"Open", "UploadComplete", "InProgress"}

_HDR = ("| Job Id | Object | Op | Type | State | Processed | Failed | Created (UTC) |\n"
        "|---|---|---|---|---|---|---|---|")


def _list_jobs(sf, kind, cutoff):
    """Page /jobs/{kind} (newest first), keep records created >= cutoff, stop early."""
    path = f"/services/data/v{sf.version}/jobs/{kind}"
    out, stop = [], False
    while path and not stop:
        page = sf.get_json(path)
        for rec in page.get("records", []):
            created = parse_sf_dt(rec.get("createdDate"))
            if created and created >= cutoff:
                rec["_kind"] = kind
                out.append(rec)
            else:
                stop = True
        nxt = page.get("nextRecordsUrl")
        path = nxt if (nxt and not stop) else None
    return out


def _detail(sf, kind, job_id):
    return sf.get_json(f"/services/data/v{sf.version}/jobs/{kind}/{job_id}")


def _failed_samples(sf, job_id, max_samples):
    text = sf.get_text(f"/services/data/v{sf.version}/jobs/ingest/{job_id}/failedResults/")
    counter, total = Counter(), 0
    for row in csv.DictReader(io.StringIO(text)):
        total += 1
        msg = (row.get("sf__Error") or "").strip()
        if msg:
            counter[msg.split(":")[0].strip()[:160] or msg[:160]] += 1
    return counter.most_common(max_samples), total


def _classify(job):
    state = job.get("state")
    failed = int(job.get("numberRecordsFailed") or 0)
    if state == TERMINAL_OK:
        return "partial" if failed > 0 else "success"
    if state == "Failed":
        return "failed"
    if state == "Aborted":
        return "aborted"
    if state in IN_FLIGHT:
        return "in_flight"
    return "other"


def _row(j):
    proc = j.get("numberRecordsProcessed", "—")
    fail = j.get("numberRecordsFailed", "—")
    return (f"| `{j['id']}` | {j.get('object','—')} | {j.get('operation','—')} "
            f"| {j.get('_kind')} | {j.get('state')} | {proc} | {fail} "
            f"| {(j.get('createdDate') or '')[:19].replace('T',' ')} |")


def collect(sf, hours, cfg):
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    kinds = cfg.get("kinds", ["ingest", "query"])
    max_samples = cfg.get("max_error_samples", 5)

    jobs = []
    for kind in kinds:
        listed = _list_jobs(sf, kind, cutoff)
        for j in listed:
            try:  # list view omits record counts; detail has them
                j.update(_detail(sf, kind, j["id"]))
            except Exception:
                pass
        jobs += listed

    buckets = {k: [] for k in ("failed", "partial", "aborted", "in_flight", "success", "other")}
    for j in jobs:
        buckets[_classify(j)].append(j)

    needs = len(buckets["failed"]) + len(buckets["partial"]) + len(buckets["aborted"])
    L = ["## Bulk API v2"]
    if not jobs:
        L.append("_No Bulk API v2 jobs created in the window._\n")
        return {"section_md": "\n".join(L), "needs_attention": 0,
                "summary": "Bulk: none"}

    if buckets["failed"] or buckets["partial"] or buckets["aborted"]:
        L.append("\n**Failures & partials**\n")
        L.append(_HDR)
        for j in buckets["failed"] + buckets["partial"] + buckets["aborted"]:
            L.append(_row(j))
        L.append("")
        for j in buckets["failed"] + buckets["partial"]:
            if j.get("_kind") != "ingest":
                continue
            try:
                samples, total = _failed_samples(sf, j["id"], max_samples)
            except Exception as e:
                L.append(f"- `{j['id']}` ({j.get('object')}) — could not read failedResults: {e}")
                continue
            if total == 0:
                continue
            L.append(f"`{j['id']}` ({j.get('object')} · {j.get('operation')}) — {total} failed row(s):")
            for msg, cnt in samples:
                L.append(f"  - ({cnt}×) {msg}")
        L.append("")

    if buckets["in_flight"]:
        L.append("**Still running**\n")
        L.append(_HDR)
        for j in buckets["in_flight"]:
            L.append(_row(j))
        L.append("")
    if buckets["success"]:
        L.append("**Succeeded**\n")
        L.append(_HDR)
        for j in buckets["success"]:
            L.append(_row(j))
        L.append("")

    summary = (f"Bulk: {len(buckets['success'])} clean, {len(buckets['partial'])} partial, "
               f"{len(buckets['failed'])} failed, {len(buckets['aborted'])} aborted, "
               f"{len(buckets['in_flight'])} running")
    return {"section_md": "\n".join(L), "needs_attention": needs, "summary": summary}
