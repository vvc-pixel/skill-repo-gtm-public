#!/usr/bin/env python3
"""Collector: Bulk API v2 ingest + query jobs.

Two depths:

  * Default (cheap) — list jobs in the window, pull each job's *detail* for
    accurate processed/failed counts, and classify by state. No result CSVs are
    downloaded. This is enough to answer "did anything fail?".

  * --bulk-results (expensive, opt-in) — for every terminal ingest job, also
    download the per-record result sets: `failedResults` (error samples +
    verified failed count) AND `successfulResults` (verified succeeded count,
    split into created vs updated). These CSVs can be as large as the job, so
    this is off by default — run it when you want record-level truth, not just
    the job-state summary. Query jobs have no failed/successful result sets
    (their output is the query results), so they're noted and skipped here.
"""

import csv
import datetime as dt
import io
from collections import Counter

from sf_common import parse_sf_dt

TERMINAL_OK = "JobComplete"
IN_FLIGHT = {"Open", "UploadComplete", "InProgress"}
# States for which per-record result sets are worth fetching in deep mode.
RESULTS_STATES = {TERMINAL_OK, "Failed", "Aborted"}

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
    """Download failedResults; return (top error samples, total failed rows)."""
    text = sf.get_text(f"/services/data/v{sf.version}/jobs/ingest/{job_id}/failedResults/")
    counter, total = Counter(), 0
    for row in csv.DictReader(io.StringIO(text)):
        total += 1
        msg = (row.get("sf__Error") or "").strip()
        if msg:
            counter[msg.split(":")[0].strip()[:160] or msg[:160]] += 1
    return counter.most_common(max_samples), total


def _success_stats(sf, job_id):
    """Download successfulResults; return (total succeeded, created) — updated = total-created."""
    text = sf.get_text(f"/services/data/v{sf.version}/jobs/ingest/{job_id}/successfulResults/")
    total, created = 0, 0
    for row in csv.DictReader(io.StringIO(text)):
        total += 1
        if (row.get("sf__Created") or "").strip().lower() == "true":
            created += 1
    return total, created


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


def _deep_results(sf, jobs, max_samples):
    """Per-record failed+successful results for terminal ingest jobs. Returns markdown lines."""
    ingest = [j for j in jobs if j.get("_kind") == "ingest" and j.get("state") in RESULTS_STATES]
    query_terminal = [j for j in jobs if j.get("_kind") == "query" and j.get("state") in RESULTS_STATES]
    L = []
    if ingest:
        L.append("**Record-level results** (downloaded per ingest job)\n")
        L.append("| Job Id | Object | Op | State | Succeeded | Created | Updated | Failed |")
        L.append("|---|---|---|---|---|---|---|---|")
        error_blocks = []
        for j in ingest:
            jid = j["id"]
            try:
                s_total, s_created = _success_stats(sf, jid)
                succ, crt, upd = s_total, s_created, s_total - s_created
            except Exception as e:
                succ = crt = upd = f"err: {str(e)[:40]}"
            try:
                samples, f_total = _failed_samples(sf, jid, max_samples)
            except Exception as e:
                samples, f_total = [], f"err: {str(e)[:40]}"
            L.append(f"| `{jid}` | {j.get('object','—')} | {j.get('operation','—')} "
                     f"| {j.get('state')} | {succ} | {crt} | {upd} | {f_total} |")
            if samples:
                block = [f"`{jid}` ({j.get('object')} · {j.get('operation')}) — {f_total} failed row(s):"]
                block += [f"  - ({cnt}×) {msg}" for msg, cnt in samples]
                error_blocks.append("\n".join(block))
        L.append("")
        if error_blocks:
            L.append("**Top errors (sampled)**\n")
            L += [b + "\n" for b in error_blocks]
    if query_terminal:
        L.append(f"_{len(query_terminal)} query job(s): no failed/successful result sets "
                 f"(their output is the query results); see processed counts above._\n")
    return L


def collect(sf, hours, cfg):
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    kinds = cfg.get("kinds", ["ingest", "query"])
    max_samples = cfg.get("max_error_samples", 5)
    deep = cfg.get("bulk_results", False)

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
        return {"section_md": "\n".join(L), "needs_attention": 0, "summary": "Bulk: none"}

    L.append(f"_Depth: {'record-level results' if deep else 'job states + counts'}._\n")

    if buckets["failed"] or buckets["partial"] or buckets["aborted"]:
        L.append("**Failures & partials**\n")
        L.append(_HDR)
        for j in buckets["failed"] + buckets["partial"] + buckets["aborted"]:
            L.append(_row(j))
        L.append("")
        if not deep:
            L.append("_Per-record error messages and verified success/created/updated counts "
                     "are not fetched by default — re-run with `--bulk-results`._\n")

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

    if deep:
        L += _deep_results(sf, jobs, max_samples)

    summary = (f"Bulk: {len(buckets['success'])} clean, {len(buckets['partial'])} partial, "
               f"{len(buckets['failed'])} failed, {len(buckets['aborted'])} aborted, "
               f"{len(buckets['in_flight'])} running" + (" (deep)" if deep else ""))
    return {"section_md": "\n".join(L), "needs_attention": needs, "summary": summary}
