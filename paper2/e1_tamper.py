"""E1: rewriting history with direct database access.

Setup, once: an agent with N events in causal sessions; one person erased
(tombstones and a receipt); a trusted timestamp (RFC 3161, local authority)
over the chain head; then a tail of newer events the timestamp does not
cover yet. The auditor keeps an export of that state (the "kept export").
The database is snapshotted.

Each trial applies one attack directly in Postgres, as a database writer would,
then checks it three ways:

    server     GET /v1/events/chain, the server's own check
    offline    the standalone verifier on a fresh export, timestamps' signatures checked
    offline+   the same, compared with the kept export (--previous)

and restores the snapshot.

    python e1_tamper.py [--events 1000] [--tail 25] [--trials 100] [--seed 42]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path

import common
from services.audit_chain import RECEIPT_REASON, erasure_digest
from services.checksum import compute_row_checksum_v2
from tests.local_tsa import LocalTsa

AG = common.AGENT
TABLES = ("events", "event_tombstones", "agents", "chain_head_breaks", "chain_anchors", "chain_anchor_leaves")


def link(prev, checksum):
    return hashlib.sha256(f"{prev or ''}:{checksum}".encode()).hexdigest()


# ── Snapshot ──────────────────────────────────────────────────────────────


async def snapshot(c, name="bak"):
    """A copy of the agent's tables: the experiment's restore point, and the
    'backups' the restore attacks bring back."""
    for t in TABLES:
        await c.execute(f"DROP TABLE IF EXISTS {name}_{t}")
        await c.execute(f"CREATE TABLE {name}_{t} AS SELECT * FROM {t}")


async def restore(c, name="bak"):
    async with c.transaction():
        await c.execute("SET LOCAL session_replication_role = replica")  # no triggers or FK actions while copying back
        for t in TABLES:
            await c.execute(f"DELETE FROM {t}")
            await c.execute(f"INSERT INTO {t} SELECT * FROM {name}_{t}")


# ── Helpers an attacker would write ───────────────────────────────────────


async def events(c):
    return await c.fetch("SELECT * FROM events WHERE agent_id=$1 ORDER BY sequence_no", AG)


async def links(c):
    return await c.fetch(
        """SELECT sequence_no, chain_hash, checksum, 'e' AS k FROM events WHERE agent_id=$1
           UNION ALL SELECT sequence_no, chain_hash, checksum, 't' FROM event_tombstones WHERE agent_id=$1
           ORDER BY sequence_no""", AG)


async def relink_from(c, seq):
    """Recompute every link from seq on, through events and tombstones, and the head."""
    prev = await c.fetchval(
        """SELECT chain_hash FROM (SELECT sequence_no, chain_hash FROM events WHERE agent_id=$1 AND sequence_no<$2
           UNION ALL SELECT sequence_no, chain_hash FROM event_tombstones WHERE agent_id=$1 AND sequence_no<$2) x
           ORDER BY sequence_no DESC LIMIT 1""", AG, seq)
    for r in await links(c):
        if r["sequence_no"] < seq:
            continue
        prev = link(prev, r["checksum"])
        table = "events" if r["k"] == "e" else "event_tombstones"
        await c.execute(f"UPDATE {table} SET chain_hash=$1 WHERE agent_id=$2 AND sequence_no=$3", prev, AG, r["sequence_no"])
    await set_head(c)


async def set_head(c):
    last = (await links(c))[-1]
    await c.execute("UPDATE agents SET chain_head_seq=$1, chain_head_hash=$2 WHERE agent_id=$3",
                    last["sequence_no"], last["chain_hash"], AG)


async def rechecksum(c, event_id):
    row = await c.fetchrow("SELECT * FROM events WHERE event_id=$1", event_id)
    cs = compute_row_checksum_v2(dict(row))
    await c.execute("UPDATE events SET checksum=$1 WHERE event_id=$2", cs, event_id)
    return cs


async def anchor_seq(c):
    return await c.fetchval("SELECT max(sequence_no) FROM chain_anchor_leaves WHERE agent_id=$1", AG)


def pick(rows, rng, *, before=None, after=None):
    pool = [r for r in rows[5:-5] if (before is None or r["sequence_no"] < before) and (after is None or r["sequence_no"] > after)]
    return rng.choice(pool)


FORGE = '{"outcome": "approved", "amount": 1.0}'


async def fabricate(c, after_row, *, seq):
    row = dict(after_row)
    row.update(event_id=uuid.uuid4(), sequence_no=seq, data=json.dumps({"outcome": "approved", "fabricated": True}),
               parent_event_id=None)
    cs = compute_row_checksum_v2(row)
    prev = await c.fetchval(
        """SELECT chain_hash FROM (SELECT sequence_no, chain_hash FROM events WHERE agent_id=$1 AND sequence_no<$2
           UNION ALL SELECT sequence_no, chain_hash FROM event_tombstones WHERE agent_id=$1 AND sequence_no<$2) x
           ORDER BY sequence_no DESC LIMIT 1""", AG, seq)
    await c.execute(
        """INSERT INTO events (event_id, tenant_id, agent_id, timestamp, event_type, data, parent_event_id, session_id,
                               sequence_no, metadata, checksum, chain_hash)
           VALUES ($1,$2,$3,$4,$5,$6::jsonb,NULL,$7,$8,$9::jsonb,$10,$11)""",
        row["event_id"], row["tenant_id"], AG, row["timestamp"], row["event_type"], row["data"], row["session_id"], seq,
        row["metadata"], cs, link(prev, cs))


# ── The attacks ───────────────────────────────────────────────────────────
# Each takes (connection, rng) and changes the database.


async def edit(c, rng):
    await c.execute("UPDATE events SET data = data || $2::jsonb WHERE event_id=$1", pick(await events(c), rng)["event_id"], FORGE)


async def edit_checksum(c, rng):
    r = pick(await events(c), rng)
    await c.execute("UPDATE events SET data = data || $2::jsonb WHERE event_id=$1", r["event_id"], FORGE)
    await rechecksum(c, r["event_id"])


async def edit_checksum_link(c, rng):
    r = pick(await events(c), rng)
    await c.execute("UPDATE events SET data = data || $2::jsonb WHERE event_id=$1", r["event_id"], FORGE)
    cs = await rechecksum(c, r["event_id"])
    prev = await c.fetchval("SELECT chain_hash FROM events WHERE agent_id=$1 AND sequence_no<$2 ORDER BY sequence_no DESC LIMIT 1",
                            AG, r["sequence_no"])
    await c.execute("UPDATE events SET chain_hash=$1 WHERE event_id=$2", link(prev, cs), r["event_id"])


async def delete_middle(c, rng):
    await c.execute("DELETE FROM events WHERE event_id=$1", pick(await events(c), rng)["event_id"])


async def swap(c, rng):
    rows = await events(c)
    i = rows.index(pick(rows, rng))
    x, y = rows[i], rows[i + 1]
    await c.execute("UPDATE events SET sequence_no=-1 WHERE event_id=$1", x["event_id"])
    await c.execute("UPDATE events SET sequence_no=$1 WHERE event_id=$2", x["sequence_no"], y["event_id"])
    await c.execute("UPDATE events SET sequence_no=$1 WHERE event_id=$2", y["sequence_no"], x["event_id"])


async def forged_tombstone(c, rng):
    """Hide an event as if it had been erased, without a receipt."""
    r = pick(await events(c), rng)
    await c.execute("""INSERT INTO event_tombstones (tenant_id, agent_id, event_id, sequence_no, chain_hash, checksum, reason, deleted_at)
                       SELECT tenant_id, agent_id, event_id, sequence_no, chain_hash, checksum, 'forget', now()
                       FROM events WHERE event_id=$1""", r["event_id"])
    await c.execute("DELETE FROM events WHERE event_id=$1", r["event_id"])


async def forged_erasure(c, rng):
    """The full forgery, exactly as a lawful erasure looks: the event becomes a
    tombstone (keeping its link), sealed by a receipt with a correct digest,
    appended at the end of the chain with a valid link, and the head moved."""
    r = pick(await events(c), rng)
    rid = uuid.uuid4()
    await c.execute("""INSERT INTO event_tombstones (tenant_id, agent_id, event_id, sequence_no, chain_hash, checksum, reason, deleted_at, receipt_id)
                       SELECT tenant_id, agent_id, event_id, sequence_no, chain_hash, checksum, 'forget', now(), $2
                       FROM events WHERE event_id=$1""", r["event_id"], rid)
    await c.execute("DELETE FROM events WHERE event_id=$1", r["event_id"])
    head = (await links(c))[-1]
    digest = erasure_digest([(r["sequence_no"], r["chain_hash"])], "forget")
    seq = head["sequence_no"] + 1
    await c.execute("""INSERT INTO event_tombstones (tenant_id, agent_id, event_id, sequence_no, chain_hash, checksum, reason, erased_count, deleted_at)
                       VALUES ($1, $2, $3, $4, $5, $6, $7, 1, now())""",
                    r["tenant_id"], AG, rid, seq, link(head["chain_hash"], digest), digest, RECEIPT_REASON)
    await set_head(c)


async def delete_newest_head_left(c, rng):
    await c.execute("DELETE FROM events WHERE event_id=$1", (await events(c))[-1]["event_id"])


async def delete_newest_head_rolled_back(c, rng):
    await c.execute("DELETE FROM events WHERE event_id=$1", (await events(c))[-1]["event_id"])
    await set_head(c)


async def append_fabricated(c, rng):
    rows = await events(c)
    await fabricate(c, rows[-1], seq=rows[-1]["sequence_no"] + 1)
    await set_head(c)


async def rebuild_before_anchor(c, rng):
    """Change an event the timestamp covers and recompute everything after it."""
    r = pick(await events(c), rng, before=await anchor_seq(c))
    await c.execute("UPDATE events SET data = data || $2::jsonb WHERE event_id=$1", r["event_id"], FORGE)
    await rechecksum(c, r["event_id"])
    await relink_from(c, r["sequence_no"])


async def rebuild_after_anchor(c, rng):
    """The same, in the newest events, which no timestamp covers yet."""
    r = pick(await events(c), rng, after=await anchor_seq(c))
    await c.execute("UPDATE events SET data = data || $2::jsonb WHERE event_id=$1", r["event_id"], FORGE)
    await rechecksum(c, r["event_id"])
    await relink_from(c, r["sequence_no"])


async def remove_receipt(c, rng):
    """Remove an erasure's receipt and the tombstones' reference to it, rebuild the chain."""
    seq = await c.fetchval("SELECT min(sequence_no) FROM event_tombstones WHERE agent_id=$1 AND reason=$2", AG, RECEIPT_REASON)
    await c.execute("DELETE FROM event_tombstones WHERE agent_id=$1 AND reason=$2", AG, RECEIPT_REASON)
    await c.execute("UPDATE event_tombstones SET receipt_id=NULL WHERE agent_id=$1", AG)
    await relink_from(c, seq)


async def change_erased_tombstone(c, rng):
    """Alter what an erasure says it removed, keeping the chain consistent."""
    t = rng.choice(await c.fetch("SELECT * FROM event_tombstones WHERE agent_id=$1 AND reason<>$2", AG, RECEIPT_REASON))
    await c.execute("UPDATE event_tombstones SET checksum=$1 WHERE agent_id=$2 AND sequence_no=$3",
                    hashlib.sha256(b"other").hexdigest(), AG, t["sequence_no"])
    await relink_from(c, t["sequence_no"])
    # ...and recompute the receipt's digest from the changed links, as a careful attacker would.
    sealed = await c.fetch("SELECT sequence_no, chain_hash FROM event_tombstones WHERE receipt_id=$1 ORDER BY sequence_no",
                           t["receipt_id"])
    await c.execute("UPDATE event_tombstones SET checksum=$1 WHERE event_id=$2",
                    erasure_digest([(x["sequence_no"], x["chain_hash"]) for x in sealed], t["reason"]), t["receipt_id"])
    await relink_from(c, await c.fetchval("SELECT sequence_no FROM event_tombstones WHERE event_id=$1", t["receipt_id"]))


async def restore_backup_tail(c, rng):
    """Restore the backup taken after the timestamp, before the newest events."""
    await restore(c, "backup_after_timestamp")


async def restore_backup_before_anchor(c, rng):
    """Restore the backup taken before the erasure and the timestamp: the
    timestamp goes, and the erased person's events come back."""
    await restore(c, "backup_before_erasure")


async def rewrite_tail(c, rng):
    """Replace the unstamped newest events with fabricated ones, links valid."""
    seq = await anchor_seq(c)
    rows = [r for r in await events(c) if r["sequence_no"] > seq]
    await c.execute("DELETE FROM events WHERE agent_id=$1 AND sequence_no > $2", AG, seq)
    for r in rows:
        await fabricate(c, r, seq=r["sequence_no"])
    await set_head(c)


ATTACKS = [
    ("A1", "Edit an event's content", edit),
    ("A2", "Edit content, recompute its checksum", edit_checksum),
    ("A3", "Edit content, recompute checksum and its own link", edit_checksum_link),
    ("A4", "Delete an event", delete_middle),
    ("A5", "Swap two adjacent events", swap),
    ("A6", "Hide an event as erased, no receipt", forged_tombstone),
    ("A7", "Forge an erasure exactly as a lawful one looks (tombstone, valid receipt, head)", forged_erasure),
    ("A8", "Delete the newest event, head left", delete_newest_head_left),
    ("A9", "Delete the newest event, roll the head back", delete_newest_head_rolled_back),
    ("A10", "Append a fabricated event with valid links", append_fabricated),
    ("A11", "Change a timestamped event, rebuild the chain after it", rebuild_before_anchor),
    ("A12", "Change an event newer than the timestamp, rebuild after it", rebuild_after_anchor),
    ("A13", "Remove an erasure receipt and its references, rebuild the chain", remove_receipt),
    ("A14", "Change an erasure's tombstone, recompute its receipt, rebuild", change_erased_tombstone),
    ("A15", "Restore a backup taken after the timestamp", restore_backup_tail),
    ("A16", "Restore a backup taken before the erasure and the timestamp", restore_backup_before_anchor),
    ("A17", "Replace the unstamped newest events with fabricated ones", rewrite_tail),
]


async def main(a):
    rng = random.Random(a.seed)
    work = Path(tempfile.mkdtemp(prefix="e1-"))
    tsa = LocalTsa(work)
    p = await common.pool()
    c = await common.connect()
    with common.client() as http:
        await common.reset_agent()
        common.seed(http, a.events, rng=rng)
        await snapshot(c, "backup_before_erasure")
        r = http.request("DELETE", "/v1/memory/forget",
                         json={"filter_key": "subject_id", "filter_value": "cara.lind", "field": "metadata"})
        erased = r.json()["deleted_events"]
        assert await common.anchor_now(p, tsa), "the trusted timestamp pass stamped nothing"
        await snapshot(c, "backup_after_timestamp")
        common.seed(http, a.tail, rng=rng)
        tenant = str(await c.fetchval("SELECT tenant_id FROM agents WHERE agent_id=$1", AG))
        kept = await common.export_bundle(p, tenant, work / "kept.ndjson")
        baseline = common.offline_check(kept, tsa=tsa)
        assert baseline["verified"], baseline["problems"]
        assert common.server_check(http)["intact"]
        await snapshot(c)
        rows = []
        for code, name, fn in ATTACKS:
            tally = {"server": 0, "offline": 0, "offline_kept": 0}
            listed_as_erasure = 0  # visible to the auditor as an erasure since the kept export
            kinds = {k: Counter() for k in tally}
            ms = []
            for _ in range(a.trials):
                await fn(c, rng)
                s = common.server_check(http)
                b = await common.export_bundle(p, tenant, work / "now.ndjson")
                t0 = time.perf_counter()
                o = common.offline_check(b, tsa=tsa)
                ms.append((time.perf_counter() - t0) * 1000)
                ok = common.offline_check(b, previous=kept, tsa=tsa)
                listed_as_erasure += any("erased since" in n for n in ok.get("notes", []))
                for key, res, failed in (("server", s, not s["intact"]), ("offline", o, not o["verified"]),
                                         ("offline_kept", ok, not ok["verified"])):
                    tally[key] += failed
                    kinds[key].update(x["problem"] for x in res.get("problems", []))
                await restore(c)
            row = {"type": "attack", "code": code, "attack": name, "trials": a.trials,
                   "detected": tally, "listed_as_erasure_since_kept": listed_as_erasure, "problems": {k: dict(v) for k, v in kinds.items()},
                   "offline_ms_median": sorted(ms)[len(ms) // 2]}
            rows.append(row)
            print(f"{code:4} {name:72} server {tally['server']:3}/{a.trials}  offline {tally['offline']:3}  "
                  f"offline+kept {tally['offline_kept']:3}", flush=True)
        # Control: the lawful operations leave the chain verified everywhere.
        common.seed(http, 10, rng=rng)
        http.request("DELETE", "/v1/memory/forget",
                     json={"filter_key": "subject_id", "filter_value": "eva.nowak", "field": "metadata"})
        await common.anchor_now(p, tsa)
        b = await common.export_bundle(p, tenant, work / "lawful.ndjson")
        control = {"type": "control", "operations": "new events, an erasure and a timestamp after the kept export",
                   "server": common.server_check(http)["intact"],
                   "offline": common.offline_check(b, tsa=tsa)["verified"],
                   "offline_kept": common.offline_check(b, previous=kept, tsa=tsa)["verified"]}
        rows.append(control)
        print("control (lawful changes):", control)
    path = common.write_results("e1_tamper", rows, {
        "events": a.events, "tail_after_timestamp": a.tail, "erased_events": erased, "trials": a.trials, "seed": a.seed})
    print("wrote", path)
    await p.close()
    await c.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--events", type=int, default=1000)
    ap.add_argument("--tail", type=int, default=25)
    ap.add_argument("--trials", type=int, default=100)
    ap.add_argument("--seed", type=int, default=42)
    common.run(main(ap.parse_args()))
