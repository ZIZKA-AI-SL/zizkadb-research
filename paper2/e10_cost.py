"""E10 (cost) and E3 (an auditor's check at scale).

One agent grows to each size in --sizes. At each size:

    write latency    single events through POST /v1/events (p50, p95, p99)
    throughput       batches of 400 through POST /v1/events/batch, events per second
    storage          bytes per event on disk, and the share of the integrity fields
    server check     GET /v1/events/chain over the whole chain
    export           the evidence bundle: seconds and megabytes
    offline check    the standalone verifier in its own process with every network
                     call blocked (E3): seconds and peak memory
    keyword search   POST /v1/search, mode keyword

    python e10_cost.py [--sizes 10000,100000,1000000]
"""

from __future__ import annotations

import argparse
import random
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import common

AG = common.AGENT  # self-hosted runs one agent

# The verifier in a fresh interpreter, isolated (-I), with sockets disabled: the
# check cannot reach ZizkaDB or anything else. Reports its peak memory.
OFFLINE = """
import resource, socket, sys, time
def refuse(*a, **k):
    raise OSError("network disabled for this check")
socket.socket = refuse
socket.create_connection = refuse
sys.argv = ["zizkadb_verify.py", sys.argv[1], "--json"]
sys.path.insert(0, sys.argv[0] if False else "{verifier_dir}")
import zizkadb_verify
t = time.perf_counter()
code = zizkadb_verify.main(sys.argv[1:])
secs = time.perf_counter() - t
peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
print("OFFLINE", code, secs, peak, file=sys.stderr)
"""


def percentile(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def grow(http, target: int, have: int, rng) -> tuple[int, float]:
    """Batches up to target; returns (events written, seconds)."""
    t0 = time.perf_counter()
    batch_size = 400
    written = 0
    while have + written < target:
        n = min(batch_size, target - have - written)
        events = [{"agent": AG, "event": rng.choice(["tool_call", "decision", "llm_call"]),
                   "session_id": f"s-{(have + written + i) // 5}",
                   "metadata": {"subject_id": f"cust-{rng.randint(1, 5000)}"},
                   "data": {"claim": f"C-{have + written + i}", "amount": round(rng.uniform(10, 9000), 2),
                            "note": "routine check of the policy terms and the claim history"}}
                  for i in range(n)]
        r = http.post("/v1/events/batch", json={"events": events})
        r.raise_for_status()
        written += n
    return written, time.perf_counter() - t0


async def measure(http, c, p, size: int, work: Path) -> dict:
    row = {"type": "size", "events": size}
    tenant = str(await c.fetchval("SELECT tenant_id FROM agents WHERE agent_id=$1", AG))
    await c.execute("VACUUM ANALYZE events")
    rel = await c.fetchval("SELECT pg_total_relation_size('events')")
    heap = await c.fetchval("SELECT pg_relation_size('events') + COALESCE(pg_total_relation_size(reltoastrelid), 0) FROM pg_class WHERE oid = 'events'::regclass")
    indexes = await c.fetchval("SELECT pg_indexes_size('events')")
    total_events = await c.fetchval("SELECT COUNT(*) FROM events")
    row["table_bytes_per_event"] = heap / max(total_events, 1)
    row["index_bytes_per_event"] = indexes / max(total_events, 1)
    integrity = await c.fetchval(
        "SELECT AVG(pg_column_size(checksum) + pg_column_size(chain_hash) + pg_column_size(sequence_no)) FROM events WHERE agent_id=$1", AG)
    row["bytes_per_event"] = rel / max(total_events, 1)
    row["integrity_bytes_per_event"] = float(integrity)

    t0 = time.perf_counter()
    check = common.server_check(http, AG)
    row["server_check_s"] = time.perf_counter() - t0
    row["server_intact"] = check["intact"]

    t0 = time.perf_counter()
    bundle = await common.export_bundle(p, tenant, work / f"bundle-{size}.ndjson", agent=AG)
    row["export_s"] = time.perf_counter() - t0
    row["bundle_mb"] = bundle.stat().st_size / 1e6

    script = OFFLINE.replace("{verifier_dir}", str(common.ROOT / "verifier"))
    out = subprocess.run([sys.executable, "-I", "-c", script, str(bundle)], capture_output=True, text=True)
    line = next(x for x in out.stderr.splitlines() if x.startswith("OFFLINE"))
    _, code, secs, peak = line.split()
    row["offline_exit"] = int(code)
    row["offline_s"] = float(secs)
    # ru_maxrss is bytes on macOS, kilobytes on Linux.
    row["offline_peak_mb"] = int(peak) / (1e6 if sys.platform == "darwin" else 1e3)
    bundle.unlink()

    lat = []
    for q in ("policy terms", "claim history amount", "C-12345"):
        for _ in range(20):
            t0 = time.perf_counter()
            http.post("/v1/search", json={"query": q, "agent": AG, "mode": "keyword", "limit": 10}).raise_for_status()
            lat.append((time.perf_counter() - t0) * 1000)
    row["keyword_search_ms_p50"] = statistics.median(lat)
    row["keyword_search_ms_p95"] = percentile(lat, 0.95)
    return row


async def main(a):
    rng = random.Random(11)
    work = Path(tempfile.mkdtemp(prefix="e10-"))
    sizes = [int(x) for x in a.sizes.split(",")]
    c = await common.connect()
    p = await common.pool()
    if not a.keep:
        await common.reset_agent(AG)
    rows = []
    with common.client() as http:
        # Single-event latency, on an empty agent and again at the end.
        def singles(n=500):
            lat = []
            for i in range(n):
                t0 = time.perf_counter()
                http.post("/v1/events", json={"agent": AG, "event": "decision", "data": {"i": i}}).raise_for_status()
                lat.append((time.perf_counter() - t0) * 1000)
            return {"p50": statistics.median(lat), "p95": percentile(lat, 0.95), "p99": percentile(lat, 0.99)}

        if not a.keep:
            rows.append({"type": "single_write_ms", "at_events": 0, **singles()})
        have = await c.fetchval("SELECT COUNT(*) FROM events WHERE agent_id=$1", AG)
        for size in sizes:
            n, secs = grow(http, size, have, rng)
            have += n
            row = await measure(http, c, p, size, work)
            row["throughput_events_per_s"] = n / secs if secs else None
            rows.append(row)
            print({k: (round(v, 3) if isinstance(v, float) else v) for k, v in row.items()}, flush=True)
        rows.append({"type": "single_write_ms", "at_events": have, **singles()})
        print(rows[-1], flush=True)
    print("wrote", common.write_results(a.name, rows, {"sizes": sizes, "agent_events_final": have, "kept_existing": a.keep}))
    await p.close()
    await c.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--sizes", default="10000,100000,1000000")
    ap.add_argument("--keep", action="store_true",
                    help="measure the events already there instead of starting from an empty agent")
    ap.add_argument("--name", default="e10_cost", help="results file name")
    common.run(main(ap.parse_args()))
