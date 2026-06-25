#!/usr/bin/env python3
"""Collector: Platform Events — WITHOUT Event Monitoring.

There is no queryable "events that failed delivery" object on a standard org, so
this is honest about what it can and can't see:

  * Publish capacity  — from /limits, any key containing "PlatformEvent".
    Nearing the cap is the only real publish-side "failure" signal available,
    because exceeding it causes publishes to be rejected/dropped.
  * Subscriber health  — best-effort query of EventBusSubscriber (lag + retries).
    Available on most orgs; if the org/version rejects it, we skip it cleanly.
  * Subscriber-side trigger/Flow failures do NOT appear here — they surface in
    the Apex section as AsyncApexJob / Flow errors. A true delivery-failure view
    would require Event Monitoring, which this org does not have.
"""


def _pct(used, mx):
    return (used / mx * 100.0) if mx else 0.0


def collect(sf, hours, cfg):
    threshold = cfg.get("event_threshold_pct", 80.0)
    needs = 0
    L = ["## Platform Events"]
    L.append("_No Event Monitoring on this org — delivery failures aren't observable. "
             "Monitoring publish capacity + subscriber lag; subscriber errors appear in the Apex section._")

    # --- publish capacity from /limits ------------------------------------ #
    try:
        limits = sf.get_json(f"/services/data/v{sf.version}/limits/")
        pe_keys = sorted(k for k in limits if "platformevent" in k.lower())
    except Exception as e:
        limits, pe_keys = {}, []
        L.append(f"\n_Could not read /limits: {e}_")

    if pe_keys:
        L.append("\n**Publish capacity (today)**\n")
        L.append("| Limit | Used | Max | % Used |")
        L.append("|---|---|---|---|")
        for k in pe_keys:
            mx = limits[k].get("Max", 0)
            rem = limits[k].get("Remaining", 0)
            used = mx - rem
            pct = _pct(used, mx)
            flag = " ⚠️" if pct >= threshold else ""
            if pct >= threshold:
                needs += 1
            L.append(f"| {k} | {used:,} | {mx:,} | {pct:.0f}%{flag} |")
        L.append("")
    elif limits:
        L.append("\n_No platform-event publish limits exposed on this edition._\n")

    # --- subscriber health (best effort) ---------------------------------- #
    try:
        subs = sf.soql(
            "SELECT Name, Type, Position, Retries, Tip FROM EventBusSubscriber "
            "ORDER BY Name"
        )
        lagging = []
        for s in subs:
            tip = s.get("Tip")
            pos = s.get("Position")
            lag = (tip - pos) if (isinstance(tip, int) and isinstance(pos, int)) else None
            retries = int(s.get("Retries") or 0)
            if retries > 0 or (lag is not None and lag > cfg.get("max_sub_lag", 1000)):
                s["_lag"] = lag
                lagging.append(s)
        if lagging:
            needs += len(lagging)
            L.append("**Subscriber health — lagging or retrying**\n")
            L.append("| Subscriber | Type | Lag (events) | Retries |")
            L.append("|---|---|---|---|")
            for s in lagging:
                L.append(f"| {s.get('Name')} | {s.get('Type')} "
                         f"| {s.get('_lag') if s.get('_lag') is not None else '—'} | {s.get('Retries',0)} |")
            L.append("")
        elif subs:
            L.append(f"_{len(subs)} event subscriber(s) — all current, no retries._\n")
    except Exception:
        L.append("_EventBusSubscriber not queryable on this org/version — subscriber lag skipped._\n")

    summary = f"Events: publish OK, {needs} signal(s)" if needs == 0 else f"Events: {needs} signal(s)"
    return {"section_md": "\n".join(L), "needs_attention": needs, "summary": summary}
