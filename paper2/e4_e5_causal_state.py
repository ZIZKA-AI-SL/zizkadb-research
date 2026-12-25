"""E4 (causal reconstruction) and E5 (state at a past moment).

E4: sessions whose events form random cause trees with a known ground truth
(each event's cause is a random earlier event of its session, or none). For
sampled events, ``why()`` must return exactly the path to the root, and the
impact view exactly the events it led to. Then one long causal path measures
the walk's latency against depth.

E5: an agent records state changes (STATE_SET, STATE_DELETE) at known times,
imported with their timestamps. At sampled moments, including exactly on and
just after a change, ``GET /v1/events/at`` must return exactly the state the
ground truth folds to, and the right number of events.

    python e4_e5_causal_state.py
"""

from __future__ import annotations

import random
import statistics
import time
from datetime import datetime, timedelta, timezone

import common

AG = common.AGENT


def e4(http, rng) -> list[dict]:
    parent: dict[str, str | None] = {}
    session_of: dict[str, str] = {}
    for s in range(60):
        sid = f"tree-{s}"
        ids: list[str] = []
        for k in range(rng.randint(5, 40)):
            cause = rng.choice(ids) if ids and rng.random() < 0.9 else None
            r = http.post("/v1/events", json={"agent": AG, "event": rng.choice(["llm_call", "tool_call", "decision"]),
                                              "session_id": sid, "parent_id": cause, "data": {"k": k}})
            r.raise_for_status()
            eid = r.json()["event_id"]
            parent[eid], session_of[eid] = cause, sid
            ids.append(eid)
    children: dict[str, list[str]] = {}
    for e, p in parent.items():
        if p:
            children.setdefault(p, []).append(e)

    def path(e):
        out = [e]
        while parent[out[-1]]:
            out.append(parent[out[-1]])
        return out

    def descendants(e):
        out, todo = set(), list(children.get(e, []))
        while todo:
            x = todo.pop()
            out.add(x)
            todo += children.get(x, [])
        return out

    sample = rng.sample(list(parent), 300)
    why_ok = impact_ok = complete_flag = 0
    for e in sample:
        got = http.get(f"/v1/events/{e}/why", params={"depth": 50}).json()
        got_ids = [x["event_id"] for x in got["chain"]]
        same = set(got_ids) == set(path(e)) and len(got_ids) == len(path(e))
        why_ok += same
        complete_flag += bool(got.get("chain_complete"))
        imp = http.get(f"/v1/events/{e}/impact", params={"depth": 50}).json()
        imp_ids = {x["event_id"] for x in imp["nodes"]} - {e}
        impact_ok += imp_ids == descendants(e)
    rows = [{"type": "e4_trees", "events": len(parent), "sessions": 60, "sampled": len(sample),
             "why_exact": why_ok, "why_marked_complete": complete_flag, "impact_exact": impact_ok}]

    # One long path: latency of why() by depth.
    prev = None
    chain = []
    for k in range(51):
        r = http.post("/v1/events", json={"agent": AG, "event": "step", "session_id": "long", "parent_id": prev,
                                          "data": {"k": k}})
        prev = r.json()["event_id"]
        chain.append(prev)
    for depth in (1, 5, 10, 25, 50):
        lat = []
        for _ in range(30):
            t0 = time.perf_counter()
            got = http.get(f"/v1/events/{chain[depth]}/why", params={"depth": 50}).json()
            lat.append((time.perf_counter() - t0) * 1000)
        assert got["chain_length"] == depth + 1, got["chain_length"]
        rows.append({"type": "e4_latency", "depth": depth, "ms_p50": statistics.median(lat),
                     "ms_p95": sorted(lat)[int(0.95 * len(lat))]})
    return rows


def e5(http, rng) -> list[dict]:
    t0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
    ops, state, truth = [], {}, []
    t = t0
    keys = [f"k{i}" for i in range(12)]
    for i in range(400):
        t += timedelta(seconds=rng.randint(1, 600), microseconds=rng.randint(0, 999999))
        if rng.random() < 0.8 or not state:
            k = rng.choice(keys)
            v = rng.choice([rng.randint(0, 100), f"v{i}", {"nested": i}, [i, i + 1], None, True])
            ops.append({"event_id": f"00000000-0000-4000-8000-{i:012d}", "agent": AG, "event": "STATE_SET",
                        "data": {k: v}, "timestamp": t.isoformat()})
            state[k] = v
        else:
            k = rng.choice(list(state))
            ops.append({"event_id": f"00000000-0000-4000-8000-{i:012d}", "agent": AG, "event": "STATE_DELETE",
                        "data": {"key": k}, "timestamp": t.isoformat()})
            state.pop(k)
        truth.append((t, dict(state), i + 1))
    for i in range(0, len(ops), 200):
        r = http.post("/v1/events/import", json={"events": ops[i:i + 200]})
        r.raise_for_status()
    moments = []
    for _ in range(150):
        j = rng.randrange(len(truth))
        moments.append(("on", j, truth[j][0]))
        moments.append(("just_after", j, truth[j][0] + timedelta(microseconds=1)))
    for j in range(len(truth) - 1):
        if rng.random() < 0.1:
            moments.append(("just_before_next", j, truth[j + 1][0] - timedelta(microseconds=1)))
    moments.append(("before_first", -1, t0))
    exact = count_ok = 0
    by_kind: dict[str, list[int]] = {}
    for kind, j, at in moments:
        want_state, want_n = (truth[j][1], truth[j][2]) if j >= 0 else ({}, 0)
        got = http.get("/v1/events/at", params={"agent": AG, "timestamp": at.isoformat()}).json()
        got_state = {k: v for k, v in got["state"].items() if k != "_last_event"}
        ok = got_state == want_state
        exact += ok
        count_ok += got["event_count"] == want_n
        by_kind.setdefault(kind, [0, 0])
        by_kind[kind][0] += ok
        by_kind[kind][1] += 1
    return [{"type": "e5_state_at", "changes": len(ops), "moments": len(moments), "state_exact": exact,
             "event_count_exact": count_ok, "by_moment": by_kind}]


async def main():
    rng = random.Random(5)
    await common.reset_agent()
    with common.client() as http:
        rows = e4(http, rng)
        for r in rows:
            print(r, flush=True)
    await common.reset_agent()
    with common.client() as http:
        rows2 = e5(http, rng)
        print(rows2[0], flush=True)
    print("wrote", common.write_results("e4_e5_causal_state", rows + rows2))


if __name__ == "__main__":
    common.run(main())
