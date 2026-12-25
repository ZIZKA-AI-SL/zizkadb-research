"""E2: does an erasure leave personal data anywhere?

An agent records claims for six people, with semantic search on (vectors in
Postgres, the embedding cache in Redis). One person, Anna Berg, is identified
by metadata.subject_id; her events carry her name, email, phone number and
free text. Searches about her fill the query cache. Exports and a database
backup are taken. Then she is erased (GDPR Art. 17) the way an operator would:
``DELETE /v1/memory/forget`` by ``subject_id``.

Every place her data could remain is then searched for her markers:

    database rows, tombstones, erasure receipts, keyword and semantic search,
    the vector column, the embedding cache (Redis), the server's own logs,
    the database files on disk (before and after VACUUM), the write-ahead log,
    exports and a backup taken before the erasure, and exports after.

Also checked: the chain still verifies and the receipt checks offline.

    python e2_erasure.py
Needs the E2 server (semantic search on): ZIZKADB_URL, PAPER_DSN and REDIS for it.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import subprocess
import tempfile
import time
from pathlib import Path

import redis

import common

AG = common.AGENT
NAME, EMAIL, PHONE = "Anna Berg", "anna.berg@example.com", "+34 600 112 233"
MARKERS = [NAME, EMAIL, PHONE, "anna.berg"]
REDIS_URL = os.getenv("PAPER_REDIS", "redis://127.0.0.1:56379/1")
PGBIN = Path(os.getenv("PGBIN", ""))
SERVER_LOGS = [Path(p) for p in os.getenv("PAPER_SERVER_LOGS", "").split(",") if p]


def found_in_bytes(blob: bytes) -> list[str]:
    return [m for m in MARKERS if m.encode() in blob]


def anna_events(n_sessions: int) -> list[dict]:
    out = []
    for i in range(n_sessions):
        claim = f"C-A{i}"
        meta = {"subject_id": "anna.berg"}
        out.append({"agent": AG, "event": "user_message", "session_id": f"anna-{i}", "metadata": meta,
                    "data": {"text": f"Hello, this is {NAME} ({EMAIL}, {PHONE}). My car was damaged, claim {claim}.",
                             "customer": "anna.berg"}})
        out.append({"agent": AG, "event": "tool_call", "session_id": f"anna-{i}", "metadata": meta, "parent_index": 0,
                    "data": {"tool": "policy_lookup", "query": EMAIL, "claim": claim}})
        out.append({"agent": AG, "event": "decision", "session_id": f"anna-{i}", "metadata": meta, "parent_index": 1,
                    "data": {"claim": claim, "outcome": "approved", "amount": 1830.5,
                             "note": f"Payout to {NAME}, phone {PHONE}"}})
    return out


async def files_with_markers(c, tables: list[str]) -> dict:
    """Search the tables' files on disk (heap and TOAST) for the markers."""
    datadir = Path(await c.fetchval("SHOW data_directory"))
    hits = {}
    for t in tables:
        rels = await c.fetch(
            """SELECT pg_relation_filepath(oid) AS path FROM pg_class
               WHERE oid = $1::regclass OR oid = (SELECT reltoastrelid FROM pg_class WHERE oid = $1::regclass)""", t)
        blob = b""
        for r in rels:
            if r["path"]:
                for f in datadir.glob(r["path"] + "*"):
                    blob += f.read_bytes()
        hits[t] = found_in_bytes(blob)
    return hits


def wal_with_markers(datadir: Path) -> list[str]:
    blob = b"".join(f.read_bytes() for f in (datadir / "pg_wal").glob("0*") if f.is_file())
    return found_in_bytes(blob)


def redis_scan(r: redis.Redis, her_keys: set[bytes]) -> dict:
    """Keys, values with a marker, and the cache entries of her texts and the
    searches about her (their keys are a hash of the exact text)."""
    keys = list(r.scan_iter(count=1000))
    with_marker = 0
    for k in keys:
        try:
            v = r.get(k)
        except redis.ResponseError:
            continue
        if v is not None and found_in_bytes(k + b" " + v):
            with_marker += 1
    return {"keys": len(keys), "with_marker": with_marker, "her_entries": len(her_keys & set(keys)),
            "embedding_keys": sum(1 for k in keys if k.startswith(b"emb"))}


async def main():
    work = Path(tempfile.mkdtemp(prefix="e2-"))
    r = redis.Redis.from_url(REDIS_URL)
    c = await common.connect()
    p = await common.pool()
    rng = random.Random(7)
    await common.reset_agent()
    with common.client() as http:
        others = [x for x in common.PEOPLE if x != "anna.berg"]
        common.seed(http, 1500, people=others, rng=rng)
        res = http.post("/v1/events/batch", json={"events": anna_events(20)})
        res.raise_for_status()
        anna_ids = [x["event_id"] for x in res.json()["results"]]
        # One untagged mention: a note about her in another customer's case, without her subject_id.
        http.post("/v1/events", json={"agent": AG, "event": "note", "metadata": {"subject_id": "ben.okafor"},
                                      "data": {"text": f"Ben says his neighbour {NAME} saw the accident."}}).raise_for_status()
        common.seed(http, 300, people=others, rng=rng)
        # Wait for the embedding worker.
        for _ in range(240):
            pending = await c.fetchval("SELECT COUNT(*) FROM events WHERE agent_id=$1 AND index_status='pending'", AG)
            if not pending:
                break
            await asyncio.sleep(1)
        indexed = await c.fetchval("SELECT COUNT(*) FROM events WHERE agent_id=$1 AND embedding IS NOT NULL", AG)
        her_vectors = [v["v"] for v in await c.fetch(
            "SELECT embedding::text AS v FROM events WHERE event_id = ANY($1::uuid[])", anna_ids)]
        from services.embeddings import _cache_key_for, event_to_text

        tenant = str(await c.fetchval("SELECT tenant_id FROM agents WHERE agent_id=$1", AG))
        model = os.getenv("LOCAL_EMBEDDINGS_MODEL", "hash-384")
        her_texts = [event_to_text(e["event"], e["data"]) for e in anna_events(20)]
        # Searches about her, as an operator or an agent would make them (they fill the query cache).
        queries = (f"what did {NAME} claim", EMAIL, "car damage payout Anna")
        her_keys = {_cache_key_for(tenant, "local", model, t).encode() for t in [*her_texts, *queries]}
        for q in queries:
            http.post("/v1/search", json={"query": q, "agent": AG, "mode": "semantic"}).raise_for_status()
            http.post("/v1/search", json={"query": q, "agent": AG, "mode": "keyword"}).raise_for_status()
        before = {
            "events_with_marker": await c.fetchval(
                "SELECT COUNT(*) FROM events WHERE agent_id=$1 AND (data::text ILIKE '%anna%' OR metadata::text ILIKE '%anna%')", AG),
            "indexed_events": indexed,
            "redis": redis_scan(r, her_keys),
            "keyword_hits": len(http.post("/v1/search", json={"query": NAME, "agent": AG, "mode": "keyword"}).json().get("results", [])),
        }
        # Copies taken before the erasure.
        export_before = work / "export-before.ndjson"
        export_before.write_bytes(http.get("/v1/events/export", params={"agent": AG}).content)
        bundle_before = await common.export_bundle(p, tenant, work / "bundle-before.ndjson")
        bundle_nocontent = await common.export_bundle(p, tenant, work / "bundle-nocontent.ndjson", include_content=False)
        dump = work / "backup-before.sql"
        subprocess.run([str(PGBIN / "pg_dump"), "-d", common.DSN, "-f", str(dump), "--table=events"], check=True)
        await c.execute("CHECKPOINT")
        disk_before = await files_with_markers(c, ["events"])

        # The erasure.
        t0 = time.perf_counter()
        out = http.request("DELETE", "/v1/memory/forget",
                           json={"filter_key": "subject_id", "filter_value": "anna.berg", "field": "metadata"}).json()
        erase_ms = (time.perf_counter() - t0) * 1000

        # The cache first: the searches below would put their own queries back in it.
        redis_after = redis_scan(r, her_keys)
        after = {
            "deleted_events": out["deleted_events"],
            "cache_cleared": out.get("cache_cleared"),
            "events_with_marker": await c.fetchval(
                "SELECT COUNT(*) FROM events WHERE agent_id=$1 AND (data::text ILIKE '%anna%' OR metadata::text ILIKE '%anna%')", AG),
            "untagged_mentions_left": await c.fetchval(
                "SELECT COUNT(*) FROM events WHERE agent_id=$1 AND data::text ILIKE '%anna berg%' AND metadata->>'subject_id' <> 'anna.berg'", AG),
            "tombstones_with_marker": await c.fetchval(
                "SELECT COUNT(*) FROM event_tombstones WHERE agent_id=$1 AND row_to_json(event_tombstones)::text ILIKE '%anna%'", AG),
            "her_vectors_in_db": await c.fetchval(
                "SELECT COUNT(*) FROM events WHERE embedding::text = ANY($1::text[])", her_vectors),
            "keyword_hits_for_erased": sum(1 for x in http.post("/v1/search", json={"query": NAME, "agent": AG, "mode": "keyword"}).json().get("results", [])
                                           if x.get("event_id") in anna_ids),
            "semantic_hits_for_erased": sum(1 for x in http.post("/v1/search", json={"query": f"what did {NAME} claim", "agent": AG, "mode": "semantic"}).json().get("results", [])
                                            if x.get("event_id") in anna_ids),
            "redis": redis_after,
            "server_logs_with_marker": {str(f.name): found_in_bytes(f.read_bytes()) for f in SERVER_LOGS if f.exists()},
        }
        await c.execute("CHECKPOINT")
        after["disk_after_erasure"] = await files_with_markers(c, ["events"])
        await c.execute("VACUUM events")
        await c.execute("CHECKPOINT")
        after["disk_after_vacuum"] = await files_with_markers(c, ["events"])
        await c.execute("VACUUM FULL events")
        await c.execute("CHECKPOINT")
        after["disk_after_vacuum_full"] = await files_with_markers(c, ["events"])
        datadir = Path(await c.fetchval("SHOW data_directory"))
        after["wal_with_marker"] = wal_with_markers(datadir)
        live = await c.fetch("SELECT data::text AS d, metadata::text AS m FROM events WHERE agent_id=$1", AG)
        after["markers_in_live_rows"] = found_in_bytes(" ".join(x["d"] + (x["m"] or "") for x in live).encode())

        # Copies: before (made before the erasure) and after.
        bundle_after = await common.export_bundle(p, tenant, work / "bundle-after.ndjson")
        copies = {
            "event_export_before": found_in_bytes(export_before.read_bytes()),
            "evidence_bundle_before": found_in_bytes(bundle_before.read_bytes()),
            "evidence_bundle_without_content": found_in_bytes(bundle_nocontent.read_bytes()),
            "backup_before": found_in_bytes(dump.read_bytes()),
            "event_export_after": found_in_bytes(http.get("/v1/events/export", params={"agent": AG}).content),
            "evidence_bundle_after": found_in_bytes(bundle_after.read_bytes()),
        }
        # Records of the exports themselves name her only by hash.
        export_records = await c.fetch("SELECT data::text AS d FROM events WHERE agent_id=$1 AND event_type='data_exported'", AG)
        copies["export_records_with_marker"] = sum(bool(found_in_bytes(x["d"].encode())) for x in export_records)

        verified = common.offline_check(bundle_after, previous=bundle_before)
        integrity = {
            "server_chain_intact": common.server_check(http)["intact"],
            "offline_verified_against_before": verified["verified"],
            "erasures_listed": verified["summary"].get("erasures"),
            "notes": verified["notes"],
        }
    rows = [{"type": "before", **before}, {"type": "after", "erase_ms": erase_ms, **after},
            {"type": "copies", **copies}, {"type": "integrity", **integrity}]
    for row in rows:
        print(json.dumps(row, default=str))
    print("wrote", common.write_results("e2_erasure", rows, {"her_events": len(anna_ids), "events_total": 1500 + len(anna_ids) + 301}))
    await p.close()
    await c.close()


if __name__ == "__main__":
    common.run(main())
