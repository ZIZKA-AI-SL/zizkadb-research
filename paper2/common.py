"""Shared harness for the paper's experiments.

Everything talks to a running ZizkaDB through its public REST API, except two
things that need the database directly: the attacks (made as someone with
write access to Postgres would make them) and the trusted-timestamp pass,
which calls the server's own anchoring code (services.anchoring.anchor_once)
with a local RFC 3161 authority so it runs on demand instead of hourly.

Environment:
    ZIZKADB_SRC   a checkout of github.com/ZIZKA-AI-SL/ZizkaDB at the tested commit
                  (default: ../../ZizkaDB, next to this repository)
    ZIZKADB_URL   the API (default http://127.0.0.1:8200)
    ZIZKADB_KEY   an API key (default the development key)
    PAPER_DSN     the API's Postgres, for attacks and scans
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import platform
import random
import subprocess
import sys
import time
from pathlib import Path

import asyncpg
import httpx

HERE = Path(__file__).resolve().parent
ROOT = Path(os.getenv("ZIZKADB_SRC", HERE.parents[1] / "ZizkaDB")).resolve()  # the ZizkaDB checkout
if not (ROOT / "core").is_dir():
    raise SystemExit(f"ZIZKADB_SRC={ROOT} is not a ZizkaDB checkout (no core/ folder)")
CORE = ROOT / "core"
sys.path.insert(0, str(CORE))

API = os.getenv("ZIZKADB_URL", "http://127.0.0.1:8200")
KEY = os.getenv("ZIZKADB_KEY", "zizkadb_dev_local")
DSN = os.getenv("PAPER_DSN", "postgresql://postgres@127.0.0.1:55433/zpaper")
RESULTS = HERE / "results"
RESULTS.mkdir(exist_ok=True)
AGENT = os.getenv("PAPER_AGENT", "claims-bot")

_spec = importlib.util.spec_from_file_location("zizkadb_verify", ROOT / "verifier" / "zizkadb_verify.py")
verifier = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verifier)


def client() -> httpx.Client:
    return httpx.Client(base_url=API, headers={"Authorization": f"Bearer {KEY}"}, timeout=7200)


def environment() -> dict:
    """What every result file records about where it ran."""
    def git(path):
        return subprocess.run(["git", "-C", str(path), "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True).stdout.strip() or None
    commit, research = git(ROOT), git(HERE)
    with client() as c:
        version = c.get("/health").json().get("version")
    return {"zizkadb": version, "commit": commit, "research_commit": research, "python": platform.python_version(),
            "machine": f"{platform.system()} {platform.machine()}", "cpus": os.cpu_count(),
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


def write_results(name: str, rows: list[dict], meta: dict | None = None) -> Path:
    path = RESULTS / f"{name}.jsonl"
    with path.open("w") as f:
        f.write(json.dumps({"type": "environment", **environment(), **(meta or {})}) + "\n")
        for r in rows:
            f.write(json.dumps(r, default=str) + "\n")
    return path


# ── A realistic agent history ─────────────────────────────────────────────

PEOPLE = ["anna.berg", "ben.okafor", "cara.lind", "dan.weiss", "eva.nowak", "farid.haddad"]


def seed(c: httpx.Client, n: int, *, agent: str = AGENT, people=PEOPLE, rng: random.Random | None = None) -> list[dict]:
    """n events in sessions of a claims agent: a decision preceded by tool calls,
    each linked to its cause; a person named in metadata.subject_id."""
    rng = rng or random.Random(0)
    written: list[dict] = []
    batch: list[dict] = []

    def flush():
        if not batch:
            return
        r = c.post("/v1/events/batch", json={"events": batch})
        r.raise_for_status()
        for item in r.json()["results"]:
            assert item["ok"], item
            written.append(item)
        batch.clear()

    session = 0
    while len(written) + len(batch) < n:
        session += 1
        person = rng.choice(people)
        sid = f"s-{session}"
        steps = rng.randint(2, 6)
        for k in range(steps):
            if len(written) + len(batch) >= n:
                break
            item = {"agent": agent, "session_id": sid, "metadata": {"subject_id": person},
                    "event": "tool_call" if k < steps - 1 else "decision",
                    "data": ({"tool": rng.choice(["policy_lookup", "fraud_score", "payout_calc"]),
                              "claim": f"C-{session}", "customer": person}
                             if k < steps - 1 else
                             {"claim": f"C-{session}", "outcome": rng.choice(["approved", "rejected", "review"]),
                              "amount": round(rng.uniform(100, 9000), 2), "customer": person})}
            if k > 0:
                item["parent_index"] = len(batch) - 1
            batch.append(item)
        if len(batch) >= 400:  # only between sessions: parent_index stays inside one batch
            flush()
    flush()
    return written


async def reset_agent(agent: str = AGENT) -> None:
    """A clean start for an experiment: the agent and everything it recorded,
    removed in the database (as deleting the agent does, without needing a
    dashboard session)."""
    c = await connect()
    try:
        async with c.transaction():
            for t in ("chain_anchor_leaves", "chain_head_breaks", "event_tombstones", "events", "agents"):
                await c.execute(f"DELETE FROM {t} WHERE agent_id = $1", agent)  # nosec - fixed table names
            await c.execute("DELETE FROM chain_anchors a WHERE NOT EXISTS "
                            "(SELECT 1 FROM chain_anchor_leaves l WHERE l.anchor_id = a.anchor_id)")
    finally:
        await c.close()


# ── Database side ─────────────────────────────────────────────────────────


async def connect() -> asyncpg.Connection:
    return await asyncpg.connect(DSN)


async def pool() -> asyncpg.Pool:
    from db.connection import _init_connection  # the server's own timestamptz codec

    return await asyncpg.create_pool(DSN, min_size=1, max_size=4, init=_init_connection)


async def anchor_now(p: asyncpg.Pool, tsa) -> dict | None:
    """One trusted-timestamp pass, with the server's code and a local TSA."""
    from services import anchoring

    return await anchoring.anchor_once(p, "http://local-tsa.test", stamp=tsa.stamp)


async def export_bundle(p: asyncpg.Pool, tenant_id: str, path: Path, *, agent: str = AGENT,
                        include_content: bool = True) -> Path:
    """The evidence bundle, built by the server's own code
    (services.evidence.evidence_lines, what GET /v1/compliance/evidence streams),
    without the export record the route adds, so checking does not write."""
    from services.evidence import evidence_lines

    with path.open("w") as f:
        async for line in evidence_lines(p, tenant_id, agent, include_content=include_content):
            f.write(line)
    return path


def offline_check(path: Path, *, previous: Path | None = None, tsa=None) -> dict:
    """The standalone verifier, as an auditor runs it (with --previous when given)."""
    bundle = verifier.read_bundle(str(path))
    heads, prev = (), ()
    if previous:
        heads = verifier.heads_from_previous(str(previous), bundle["header"]["agent"], bundle["header"]["tenant_id"])
        prev = [("the kept export", verifier.read_bundle(str(previous)))]
    kw = {"ca": str(tsa.ca), "untrusted": str(tsa.dir / "tsa.crt")} if tsa else {}
    return verifier.verify(bundle, known_heads=heads, previous=prev, **kw)


def server_check(c: httpx.Client, agent: str = AGENT) -> dict:
    return c.get("/v1/events/chain", params={"agent": agent}).json()


def run(coro):
    return asyncio.run(coro)
