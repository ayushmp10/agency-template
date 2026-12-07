"""Usage ledger: one JSON line per Claude call or paid Google call, kept across restarts.

Claude runs on the subscription, so `api_usd` is what the same tokens would
cost on the pay-as-you-go API: a gauge for how much plan usage a step takes,
not money spent. Claude Code does not report how much of the plan's limit is
left, so the dashboard shows what was used, never a remaining percentage.
Google Places calls are counted, not priced (the price depends on your Google
billing tier and free credit).
"""

import contextvars
import json
import os
import time
from collections import defaultdict
from pathlib import Path

LEDGER = Path(os.environ.get("AGENCY_USAGE_LEDGER", Path(__file__).parent / ".work" / "usage.jsonl"))

# Which job and lead the current call belongs to; set by the campaign loop.
context: contextvars.ContextVar[dict] = contextvars.ContextVar("usage_context", default={})


def record(kind: str, **fields) -> None:
    entry = {"ts": time.time(), "kind": kind, **context.get(), **fields}
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def _entries():
    if not LEDGER.exists():
        return []
    out = []
    for line in LEDGER.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def _empty():
    return {"calls": 0, "input": 0, "output": 0, "cache_read": 0, "api_usd": 0.0, "seconds": 0.0}


def _add(bucket: dict, e: dict) -> None:
    bucket["calls"] += 1
    bucket["input"] += e.get("input", 0) + e.get("cache_write", 0)
    bucket["output"] += e.get("output", 0)
    bucket["cache_read"] += e.get("cache_read", 0)
    bucket["api_usd"] += e.get("api_usd", 0.0)
    bucket["seconds"] += e.get("seconds", 0.0)


def summary() -> dict:
    now = time.time()
    day_start = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
    windows = {"today": day_start, "7d": now - 7 * 86400, "all": 0}
    totals = {w: _empty() for w in windows}
    google = {w: defaultdict(int) for w in windows}
    sites = {w: 0 for w in windows}
    by_step: dict[str, dict] = defaultdict(_empty)
    by_model: dict[str, dict] = defaultdict(_empty)
    leads: dict[str, dict] = {}

    for e in _entries():
        ts, kind = e.get("ts", 0), e.get("kind")
        in_w = [w for w, start in windows.items() if ts >= start]
        if kind == "claude":
            for w in in_w:
                _add(totals[w], e)
            if ts >= windows["7d"]:
                _add(by_step[e.get("step", "?")], e)
                _add(by_model[e.get("model", "?")], e)
            lead = e.get("lead")
            if lead:
                L = leads.setdefault(lead, {"lead": lead, "job": e.get("job"), "last": ts, "outcome": "in progress", **_empty()})
                _add(L, e)
                L["last"] = max(L["last"], ts)
        elif kind.startswith("google_"):
            for w in in_w:
                google[w][kind] += e.get("count", 1)
        elif kind == "site":
            for w in in_w:
                sites[w] += 1
            L = leads.setdefault(e.get("lead", "?"), {"lead": e.get("lead"), "job": e.get("job"), "last": ts, **_empty()})
            L["outcome"] = "published"
            L["url"] = e.get("url")
        elif kind == "lead_end":
            L = leads.get(e.get("lead"))
            if L and L.get("outcome") != "published":
                L["outcome"] = e.get("outcome", "stopped")

    built_7d = sites["7d"]
    return {
        "totals": totals,
        "google": {w: dict(v) for w, v in google.items()},
        "sites": sites,
        "per_site_7d": {k: (v / built_7d if built_7d else None) for k, v in totals["7d"].items()},
        "by_step": dict(by_step),
        "by_model": dict(by_model),
        "leads": sorted(leads.values(), key=lambda x: x["last"], reverse=True)[:12],
    }
