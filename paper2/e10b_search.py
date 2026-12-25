"""E10b: keyword search latency by how many events a query matches.

Run after e10_cost.py, on the same agent. E10 mixed common and selective
queries; ranking cost grows with the number of matches, so here each kind is
measured on its own, with the number of events it matches.

    python e10b_search.py
"""

from __future__ import annotations

import statistics
import time

import common

AG = common.AGENT
QUERIES = {
    "one event (a claim id)": "C-123457",
    "about a third (an event type)": "decision",
    "every event (a phrase in all notes)": "policy terms",
}


async def main():
    c = await common.connect()
    rows = []
    total = await c.fetchval("SELECT COUNT(*) FROM events WHERE agent_id=$1", AG)
    with common.client() as http:
        for label, q in QUERIES.items():
            matches = await c.fetchval(
                """SELECT COUNT(*) FROM events WHERE agent_id=$1 AND
                   (to_tsvector('simple', event_type) || jsonb_to_tsvector('simple', data, '["string","numeric"]'))
                   @@ plainto_tsquery('simple', $2)""", AG, q)
            lat = []
            for _ in range(10):
                t0 = time.perf_counter()
                r = http.post("/v1/search", json={"query": q, "agent": AG, "mode": "keyword", "limit": 10})
                r.raise_for_status()
                lat.append((time.perf_counter() - t0) * 1000)
            row = {"type": "keyword_search", "query_kind": label, "events": total, "matches_approx": matches,
                   "ms_p50": statistics.median(lat), "ms_max": max(lat)}
            rows.append(row)
            print(row, flush=True)
    print("wrote", common.write_results("e10b_search", rows))
    await c.close()


if __name__ == "__main__":
    common.run(main())
