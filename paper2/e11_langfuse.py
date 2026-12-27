"""E11 on Langfuse (open source, self-hosted v3): the same tests as e11_compare.py.

Traces go in through Langfuse's public ingestion API and are read back
through its public API. Langfuse v3 keeps traces in ClickHouse, so the
database-writer changes (T1, T2) are ClickHouse mutations, made the way
someone with access to that database would make them. T3 erases through the
public API (DELETE /api/public/traces/{id}) and then searches ClickHouse and
Postgres for the person's data and for any record of the erasure.

ClickHouse stores columns compressed, so a plaintext scan of its files says
nothing; leftover bytes on disk are not measured here.

    python e11_langfuse.py      (after vm/langfuse.sh)
"""

from __future__ import annotations

import json
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx

D = Path("/opt/zizkadb-paper/langfuse")
URL = "http://localhost:3000"
NAME, EMAIL = "Anna Berg", "anna.berg@example.com"
OUT = Path(__file__).resolve().parent / "results" / "e11_langfuse.jsonl"


def keys() -> tuple[str, str]:
    env = dict(line.split("=", 1) for line in (D / "keys.env").read_text().split() if "=" in line)
    return env["LANGFUSE_INIT_PROJECT_PUBLIC_KEY"], env["LANGFUSE_INIT_PROJECT_SECRET_KEY"]


def ch(sql: str) -> str:
    """ClickHouse, as the compose file sets it up (user clickhouse)."""
    r = subprocess.run(["docker", "compose", "exec", "-T", "clickhouse", "clickhouse-client",
                        "--user", "clickhouse", "--password", "clickhouse", "--query", sql],
                       cwd=D, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[-500:])
    return r.stdout.strip()


def pg(sql: str) -> str:
    r = subprocess.run(["docker", "compose", "exec", "-T", "postgres", "psql", "-U", "postgres", "-tAc", sql],
                       cwd=D, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[-500:])
    return r.stdout.strip()


def main():
    pk, sk = keys()
    http = httpx.Client(base_url=URL, auth=(pk, sk), timeout=60)
    res = {"type": "system", "system": "langfuse"}
    try:
        res["version"] = http.get("/api/public/health").json().get("version")
    except Exception:  # noqa: BLE001
        res["version"] = None

    people = {"anna": (NAME, EMAIL)} | {f"p{i}": (f"Person {i}", f"p{i}@example.com") for i in range(5)}
    traces: dict[str, list[str]] = {}
    batch = []
    for key, (name, email) in people.items():
        for k in range(5):
            tid = str(uuid.uuid4())
            traces.setdefault(key, []).append(tid)
            batch.append({"id": str(uuid.uuid4()), "timestamp": datetime.now(timezone.utc).isoformat(),
                          "type": "trace-create",
                          "body": {"id": tid, "name": "claim", "input": f"{name} ({email}) reports damage, claim C-{key}-{k}",
                                   "output": {"claim": f"C-{key}-{k}", "outcome": "approved", "payee": name},
                                   "metadata": {"email": email}}})
    r = http.post("/api/public/ingestion", json={"batch": batch})
    res["ingestion_status"] = r.status_code
    if r.status_code not in (200, 207) or r.json().get("errors"):
        raise SystemExit(f"ingestion failed ({r.status_code}): {r.text[:300]}; no result is written")
    all_ids = [t for ts in traces.values() for t in ts]
    for _ in range(120):
        found = sum(http.get(f"/api/public/traces/{t}").status_code == 200 for t in all_ids[:3] + all_ids[-3:])
        if found == 6:
            break
        time.sleep(2)
    time.sleep(5)

    # T1: edit a trace's output in ClickHouse.
    target = traces["p1"][2]
    ch(f"ALTER TABLE traces UPDATE output = '{{\"claim\": \"x\", \"outcome\": \"rejected\"}}' "
       f"WHERE id = '{target}' SETTINGS mutations_sync = 2")
    got = http.get(f"/api/public/traces/{target}")
    res["T1_edit_served"] = "rejected" in got.text
    res["T1_reported"] = any(w in got.text.lower() for w in ("tamper", "integrity", "checksum", "mismatch"))
    # T2: delete a trace in ClickHouse.
    gone = traces["p2"][1]
    ch(f"ALTER TABLE traces DELETE WHERE id = '{gone}' SETTINGS mutations_sync = 2")
    got = http.get(f"/api/public/traces/{gone}")
    res["T2_deleted_served_as_missing"] = got.status_code == 404
    res["T2_reported"] = any(w in got.text.lower() for w in ("integrity", "gap", "tamper"))

    # T3: erase Anna through the public API.
    t0 = time.perf_counter()
    res["T3_api_status"] = sorted({http.delete(f"/api/public/traces/{t}").status_code for t in traces["anna"]})
    ids = "', '".join(traces["anna"])
    for _ in range(90):  # deletion is processed by the worker
        left = ch(f"SELECT count() FROM traces FINAL WHERE id IN ('{ids}')")
        if left == "0":
            break
        time.sleep(2)
    res["T3_erase_s"] = time.perf_counter() - t0
    res["T3_rows_with_marker"] = {}
    for table in ("traces", "observations", "scores"):
        try:
            res["T3_rows_with_marker"][table] = int(ch(
                f"SELECT count() FROM {table} FINAL WHERE positionCaseInsensitive(toString(tuple(*)), 'anna') > 0"))
        except RuntimeError as exc:
            res["T3_rows_with_marker"][table] = f"error: {exc}"[:200]
    # Any record that the erasure happened, in either database.
    record = {}
    for table in ch("SHOW TABLES").split():
        try:
            n = int(ch(f"SELECT count() FROM `{table}` WHERE "
                       + " OR ".join(f"positionCaseInsensitive(toString(tuple(*)), '{t}') > 0" for t in traces["anna"])))
            if n:
                record[f"clickhouse.{table}"] = n
        except (RuntimeError, ValueError):
            pass
    for table in pg("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").split():
        try:
            n = int(pg(f'SELECT COUNT(*) FROM "{table}" x WHERE row_to_json(x)::text ILIKE ANY (ARRAY['
                       + ", ".join(f"'%{t}%'" for t in traces["anna"]) + "])"))
            if n:
                record[f"postgres.{table}"] = n
        except (RuntimeError, ValueError):
            pass
    res["T3_record_of_erasure"] = record or False
    res["T3_disk"] = "not measured: ClickHouse stores columns compressed"
    try:
        # Endpoint paths only: words like "chain" or "verify" also occur in
        # unrelated text (LangChain, email verification).
        import re
        spec = httpx.get(f"{URL}/generated/api/openapi.yml", timeout=30).text
        paths = re.findall(r"^  (/[^\s:]+):", spec, re.M)
        res["T4_paths_total"] = len(paths)
        res["T4_verification_paths"] = [p for p in paths if re.search(r"verif|integrit|checksum|hash|chain", p, re.I)]
    except Exception as exc:  # noqa: BLE001
        res["T4_verification_interface"] = f"openapi not read: {exc}"[:200]
    print(res)
    with OUT.open("w") as f:
        f.write(json.dumps({"type": "environment", "note": "Langfuse self-hosted, docker compose of the pinned v3 release (vm/langfuse.sh LF_VERSION)"}) + "\n")
        f.write(json.dumps(res, default=str) + "\n")
    print("wrote", OUT)


if __name__ == "__main__":
    main()
