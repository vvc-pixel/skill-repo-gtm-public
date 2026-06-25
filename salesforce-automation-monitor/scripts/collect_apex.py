#!/usr/bin/env python3
"""Collector: scheduled/batch/queueable/future Apex.

Two distinct failure modes are covered, because they fail differently:
  1. Ran and failed  -> AsyncApexJob.Status in (Failed, Aborted) or NumberOfErrors > 0.
  2. Should have fired and didn't (the silent one) -> CronTrigger in ERROR/DELETED,
     or a WAITING schedule whose NextFireTime is already in the past.
"""

import datetime as dt

from sf_common import parse_sf_dt, soql_get

# Apex job types worth reporting (skip framework noise like ApexToken/TestRequest).
APEX_JOB_TYPES = ("BatchApex", "ScheduledApex", "Queueable", "Future", "BatchApexWorker")
RUNNING = {"Queued", "Preparing", "Processing", "Holding"}

# CronJobDetail.JobType codes -> friendly label.
CRON_TYPES = {"1": "DataExport", "3": "DashboardRefresh", "4": "ReportingSnapshot",
              "6": "ScheduledFlow", "7": "ScheduledApex", "8": "ReportRun", "9": "BatchJob"}


def _apex_failed(j):
    return j.get("Status") in ("Failed", "Aborted") or int(j.get("NumberOfErrors") or 0) > 0


def collect(sf, hours, cfg):
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    now = dt.datetime.now(dt.timezone.utc)
    lit = sf.soql_lit(cutoff)
    types_in = ", ".join(f"'{t}'" for t in APEX_JOB_TYPES)

    jobs = sf.soql(
        "SELECT Id, JobType, ApexClass.Name, MethodName, Status, ExtendedStatus, "
        "NumberOfErrors, JobItemsProcessed, TotalJobItems, CreatedDate, CompletedDate, "
        "CreatedBy.Name FROM AsyncApexJob "
        f"WHERE CreatedDate >= {lit} AND JobType IN ({types_in}) ORDER BY CreatedDate DESC"
    )

    failed = [j for j in jobs if _apex_failed(j)]
    running = [j for j in jobs if j.get("Status") in RUNNING]
    completed = [j for j in jobs if j.get("Status") == "Completed" and not _apex_failed(j)]

    # Schedule health (the silent-miss check). Small table; query all.
    cron = sf.soql(
        "SELECT Id, CronJobDetail.Name, CronJobDetail.JobType, State, "
        "NextFireTime, PreviousFireTime, TimesTriggered FROM CronTrigger"
    )
    stuck = []
    for c in cron:
        state = c.get("State")
        nft = parse_sf_dt(c.get("NextFireTime"))
        overdue = state in ("WAITING", "ACQUIRED") and nft is not None and nft < now
        if state in ("ERROR", "DELETED", "BLOCKED", "PAUSED_BLOCKED") or overdue:
            c["_reason"] = "overdue" if overdue else state
            stuck.append(c)

    needs = len(failed) + len(stuck)
    L = ["## Apex (scheduled / batch / queueable / future)"]

    if failed:
        L.append("\n**Failed jobs**\n")
        L.append("| Apex Class | Type | Status | Errors | Items | Ext. Status | Created (UTC) |")
        L.append("|---|---|---|---|---|---|---|")
        for j in failed:
            ext = (j.get("ExtendedStatus") or "")[:80]
            items = f"{j.get('JobItemsProcessed','—')}/{j.get('TotalJobItems','—')}"
            L.append(f"| {soql_get(j,'ApexClass.Name')} | {j.get('JobType')} "
                     f"| {j.get('Status')} | {j.get('NumberOfErrors',0)} | {items} | {ext} "
                     f"| {(j.get('CreatedDate') or '')[:19].replace('T',' ')} |")
        L.append("")

    if stuck:
        L.append("**Schedule problems** (did not / will not fire as expected)\n")
        L.append("| Scheduled Job | Cron Type | State | Reason | Next Fire | Prev Fire |")
        L.append("|---|---|---|---|---|---|")
        for c in stuck:
            ct = CRON_TYPES.get(str(soql_get(c, "CronJobDetail.JobType", "")), soql_get(c, "CronJobDetail.JobType"))
            L.append(f"| {soql_get(c,'CronJobDetail.Name')} | {ct} | {c.get('State')} "
                     f"| {c.get('_reason')} | {(c.get('NextFireTime') or '—')[:19].replace('T',' ')} "
                     f"| {(c.get('PreviousFireTime') or '—')[:19].replace('T',' ')} |")
        L.append("")

    if not failed and not stuck:
        L.append(f"\n_No Apex failures or schedule problems. {len(completed)} completed, "
                 f"{len(running)} running in window; {len(cron)} active schedule(s) healthy._\n")
    elif running or completed:
        L.append(f"_Also: {len(completed)} completed clean, {len(running)} still running._\n")

    summary = f"Apex: {len(failed)} failed, {len(stuck)} schedule issue(s), {len(completed)} clean"
    return {"section_md": "\n".join(L), "needs_attention": needs, "summary": summary}
