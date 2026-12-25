"""E6 (human oversight and suspension) and E9 (behavior change detection).

E6, through the Python SDK, the way an agent and an operator use it:
  - stop: an agent loops "guard() then act"; an operator suspends it at a
    random moment. Measured: the actions started after the suspension was
    recorded, and the time from the operator's request to the agent stopping.
  - record: the suspension and resumption are events in the agent's chain, and
    the chain still verifies.
  - automation bias: decisions reviewed by people. A rubber-stamp group
    (every decision approved within seconds) must raise both signals; a careful
    group (varied outcomes, minutes per review) must raise none.

E9: synthetic agent history with a known change injected between two periods,
imported with timestamps. For each kind and size of change, repeated with
different seeds, the share of runs where behavior change flags the right check;
with no change injected, the share of runs where anything is flagged.

    python e6_e9_oversight_drift.py
"""

from __future__ import annotations

import asyncio
import random
import statistics
import sys
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone

import common

sys.path.insert(0, str(common.ROOT / "sdk" / "python"))
from zizkadb import ZizkaDB  # noqa: E402
from zizkadb.exceptions import AgentSuspendedError  # noqa: E402

AG = common.AGENT


# ── E6 ────────────────────────────────────────────────────────────────────


async def e6_stop(trials: int, rng) -> dict:
    after_counts, stop_ms = [], []
    async with ZizkaDB(api_key=common.KEY, host=common.API) as db:
        await db.log(AG, "decision", {"setup": True})
        for _ in range(trials):
            stopped = asyncio.Event()
            suspended_at: dict = {}
            started_after = 0

            async def agent():
                nonlocal started_after
                while True:
                    try:
                        await db.guard(AG)
                    except AgentSuspendedError:
                        suspended_at["stopped"] = time.perf_counter()
                        stopped.set()
                        return
                    if "recorded" in suspended_at:
                        started_after += 1
                    await db.log(AG, "decision", {"claim": "x"})

            task = asyncio.create_task(agent())
            await asyncio.sleep(rng.uniform(0.05, 0.3))
            t0 = time.perf_counter()
            await db.suspend(AG, "Operator stop for the experiment")
            suspended_at["recorded"] = time.perf_counter()
            await asyncio.wait_for(stopped.wait(), 10)
            await task
            after_counts.append(started_after)
            stop_ms.append((suspended_at["stopped"] - t0) * 1000)
            await db.resume(AG, "Experiment trial done")
    return {"type": "e6_stop", "trials": trials,
            "actions_started_after_recorded": {"max": max(after_counts), "total": sum(after_counts)},
            "stop_ms_p50": statistics.median(stop_ms), "stop_ms_p95": sorted(stop_ms)[int(0.95 * trials)],
            "stop_ms_max": max(stop_ms)}


async def e6_record(http) -> dict:
    events = http.get("/v1/events", params={"agent": AG, "limit": 1000}).json()
    rows = events if isinstance(events, list) else events.get("events", [])
    kinds = {r.get("event") or r.get("event_type") for r in rows}
    return {"type": "e6_record", "suspension_events_in_chain": "agent_suspended" in kinds,
            "resume_events_in_chain": "agent_resumed" in kinds,
            "chain_intact": common.server_check(http)["intact"]}


async def e6_bias(rng) -> list[dict]:
    out = []
    base = datetime.now(timezone.utc) - timedelta(days=2)
    async with ZizkaDB(api_key=common.KEY, host=common.API) as db:
        for group, fast, varied in (("rubber_stamp", True, False), ("careful", False, True)):
            await common.reset_agent()
            imported = []
            for i in range(40):
                t = base + timedelta(minutes=10 * i)
                did = str(uuid.uuid4())
                imported.append({"event_id": did, "agent": AG, "event": "decision", "timestamp": t.isoformat(),
                                 "data": {"claim": f"C-{i}", "outcome": "approve"}})
                delay = timedelta(seconds=rng.uniform(2, 6)) if fast else timedelta(minutes=rng.uniform(3, 20))
                verdict = "approved" if not varied else rng.choice(["approved", "approved", "overridden", "rejected"])
                imported.append({"event_id": str(uuid.uuid4()), "agent": AG, "event": "review", "parent_id": did,
                                 "timestamp": (t + delay).isoformat(),
                                 "data": {"decision": verdict, "reviewer": rng.choice(["ana", "ben", "cy"])}})
            with common.client() as http:
                http.post("/v1/events/import", json={"events": imported}).raise_for_status()
                o = http.get(f"/v1/compliance/agents/{AG}/oversight",
                             params={"from": (base - timedelta(hours=1)).isoformat(),
                                     "to": (base + timedelta(days=1)).isoformat()}).json()
            out.append({"type": "e6_bias", "group": group, "decisions": o["decisions"], "reviewed": o["reviewed"],
                        "approval_pct": o.get("approval_pct"), "median_seconds_to_review": o.get("median_seconds_to_review"),
                        "signals": sorted(s["signal"] for s in o.get("automation_bias_signals", []))})
    return out


# ── E9 ────────────────────────────────────────────────────────────────────


def period_events(rng, start: datetime, sessions: int, *, error_rate: float, tool_mix: dict, steps: tuple):
    out = []
    for s in range(sessions):
        t = start + timedelta(seconds=rng.uniform(0, 23 * 3600))
        sid = f"{start:%Y%m%d}-{s}-{uuid.uuid4().hex[:6]}"
        n = rng.randint(*steps)
        for k in range(n):
            tool = rng.choices(list(tool_mix), weights=list(tool_mix.values()))[0]
            ev = {"event_id": str(uuid.uuid4()), "agent": AG, "session_id": sid, "timestamp": t.isoformat(),
                  "event": "tool_call", "data": {"tool": tool}}
            if rng.random() < error_rate:
                ev["event"] = "tool_error"
                ev["data"]["error"] = "timeout"
            out.append(ev)
            t += timedelta(seconds=rng.uniform(1, 20))
    return out


BASE = {"error_rate": 0.02, "tool_mix": {"policy_lookup": 0.5, "fraud_score": 0.3, "payout_calc": 0.2}, "steps": (3, 7)}
CHANGES = [
    ("none", 0, {}),
    ("error_rate", 0.01, {"error_rate": 0.03}),
    ("error_rate", 0.02, {"error_rate": 0.04}),
    ("error_rate", 0.05, {"error_rate": 0.07}),
    ("tool_share", 0.05, {"tool_mix": {"policy_lookup": 0.45, "fraud_score": 0.35, "payout_calc": 0.2}}),
    ("tool_share", 0.10, {"tool_mix": {"policy_lookup": 0.40, "fraud_score": 0.40, "payout_calc": 0.2}}),
    ("tool_share", 0.20, {"tool_mix": {"policy_lookup": 0.30, "fraud_score": 0.50, "payout_calc": 0.2}}),
    ("session_length", 0.20, {"steps": (4, 8)}),
    ("session_length", 0.40, {"steps": (5, 9)}),
]
EXPECTED_CHECK = {"error_rate": "error_rate", "tool_share": "tool", "session_length": "session_events"}  # check groups


async def e9(runs: int) -> list[dict]:
    out = []
    t_prev = datetime(2026, 12, 1, tzinfo=timezone.utc)
    t_cur = t_prev + timedelta(days=1)
    for kind, size, change in CHANGES:
        hits = anything = 0
        groups = Counter()
        for run in range(runs):
            rng = random.Random(1000 * run + hash(kind) % 997 + int(size * 100))
            await common.reset_agent()
            cur = {**BASE, **change}
            evs = period_events(rng, t_prev, 400, **BASE) + period_events(rng, t_cur, 400, **cur)
            with common.client() as http:
                for i in range(0, len(evs), 1000):
                    http.post("/v1/events/import", json={"events": evs[i:i + 1000]}).raise_for_status()
                r = http.get(f"/v1/agents/{AG}/behavior-change",
                             params={"window": "custom", "from": t_cur.isoformat(),
                                     "to": (t_cur + timedelta(days=1)).isoformat()}).json()
            flagged = [c for c in r.get("checks", []) if c.get("flagged")]
            anything += bool(flagged)
            groups.update(c["group"] for c in flagged)
            if kind != "none":
                hits += any(c["group"] == EXPECTED_CHECK[kind] for c in flagged)
        row = {"type": "e9", "change": kind, "size": size, "runs": runs,
               "flagged_right_check": hits if kind != "none" else None, "flagged_anything": anything,
               "flagged_groups": dict(groups)}
        print(row, flush=True)
        out.append(row)
    return out


async def main():
    rng = random.Random(9)
    rows = []
    await common.reset_agent()
    rows.append(await e6_stop(50, rng))
    print(rows[-1], flush=True)
    with common.client() as http:
        rows.append(await e6_record(http))
    print(rows[-1], flush=True)
    rows += await e6_bias(rng)
    print(rows[-2:], flush=True)
    rows += await e9(int(sys.argv[1]) if len(sys.argv) > 1 else 20)
    print("wrote", common.write_results("e6_e9_oversight_drift", rows))


if __name__ == "__main__":
    common.run(main())
