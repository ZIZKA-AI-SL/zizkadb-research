"""E11: the same tests on other systems an agent's record could be kept in.

Systems:
  phoenix     Arize Phoenix (open source, self-hosted, Postgres storage):
              spans sent over OTLP, read and deleted through its REST API.
  audit_table a plain Postgres audit table, the common do-it-yourself pattern:
              INSERT-only for the application, a trigger refusing UPDATE and
              DELETE.

Tests, each through the system's own interface:
  T1 edit a stored record in the database        does any interface report it?
  T2 delete a stored record in the database      does any interface report it?
  T3 erase a person through the system's API     is there a record that it
                                                 happened (and of what)? does
                                                 their data remain in rows or
                                                 on disk after VACUUM?
  T4 independent check                           can an auditor verify the
                                                 record without trusting the
                                                 operator?

"Reported" means the system says so through an interface it offers (an API
answer, a check, an export). Neither system offers a check, so T1 and T2 can
only show whether the changed or missing data is served without any sign.
ZizkaDB's results for the same questions are E1 and E2.

    python e11_compare.py
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from pathlib import Path

import asyncpg
import httpx

PHX = os.getenv("PHOENIX_URL", "http://127.0.0.1:6006")
PHX_DSN = os.getenv("PHOENIX_DSN", "postgresql://postgres@127.0.0.1:55433/zpaper_phx")
ADMIN = os.getenv("PAPER_ADMIN_DSN", "postgresql://postgres@127.0.0.1:55433/postgres")
NAME, EMAIL = "Anna Berg", "anna.berg@example.com"
MARKERS = [NAME, EMAIL]
OUT = Path(__file__).resolve().parent / "results" / "e11_compare.jsonl"


def found(blob: bytes) -> list[str]:
    return [m for m in MARKERS if m.encode() in blob]


async def disk_has(conn, table: str) -> list[str]:
    datadir = Path(await conn.fetchval("SHOW data_directory"))
    blob = b""
    for r in await conn.fetch(
            "SELECT pg_relation_filepath(oid) AS p FROM pg_class WHERE oid = $1::regclass "
            "OR oid = (SELECT reltoastrelid FROM pg_class WHERE oid = $1::regclass)", table):
        if r["p"]:
            for f in datadir.glob(r["p"] + "*"):
                blob += f.read_bytes()
    return found(blob)


# ── Phoenix ───────────────────────────────────────────────────────────────


def send_spans(n_people: int = 6, per_person: int = 5) -> dict[str, list[str]]:
    """Spans over OTLP/HTTP, one trace per claim; returns trace ids by person."""
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": "claims-bot",
                                                        "openinference.project.name": "default"}))
    provider.add_span_processor(SimpleSpanProcessor(OTLPSpanExporter(endpoint=f"{PHX}/v1/traces")))
    tracer = provider.get_tracer("e11")
    people = {"anna": (NAME, EMAIL)} | {f"p{i}": (f"Person {i}", f"p{i}@example.com") for i in range(n_people - 1)}
    traces: dict[str, list[str]] = {}
    for key, (name, email) in people.items():
        for k in range(per_person):
            with tracer.start_as_current_span("claim", attributes={
                    "input.value": f"{name} ({email}) reports damage, claim C-{key}-{k}",
                    "customer.email": email}) as root:
                with tracer.start_as_current_span("decision", attributes={
                        "output.value": json.dumps({"claim": f"C-{key}-{k}", "outcome": "approved", "payee": name})}):
                    pass
                traces.setdefault(key, []).append(format(root.get_span_context().trace_id, "032x"))
    provider.shutdown()
    return traces


async def phoenix(http: httpx.Client) -> dict:
    traces = send_spans()
    c = await asyncpg.connect(PHX_DSN)
    for _ in range(60):
        if await c.fetchval("SELECT COUNT(*) FROM spans") >= 60:
            break
        await asyncio.sleep(1)
    res = {"system": "phoenix", "version": http.get("/arize_phoenix_version").text.strip() or None}

    def spans():
        r = http.get("/v1/projects/default/spans", params={"limit": 1000})
        r.raise_for_status()
        return r.json()["data"]

    before = spans()
    # T1: edit a decision's output in the database.
    target = await c.fetchrow("SELECT id, span_id FROM spans WHERE name = 'decision' ORDER BY id LIMIT 1 OFFSET 7")
    await c.execute("""UPDATE spans SET attributes = jsonb_set(attributes, '{output,value}', '"{\\"outcome\\": \\"rejected\\"}"')
                       WHERE id = $1""", target["id"])
    after = spans()
    edited = next(s for s in after if s["context"]["span_id"] == target["span_id"])
    res["T1_edit_served"] = "rejected" in json.dumps(edited)
    res["T1_reported"] = any(k in json.dumps(after).lower() for k in ("tamper", "integrity", "checksum", "mismatch"))
    # T2: delete a span in the database.
    gone = await c.fetchrow("SELECT id, span_id FROM spans WHERE name = 'decision' ORDER BY id LIMIT 1 OFFSET 9")
    await c.execute("DELETE FROM spans WHERE id = $1", gone["id"])
    after2 = spans()
    res["T2_deleted_served_as_missing"] = len(after2) == len(before) - 1
    res["T2_reported"] = any(k in json.dumps(after2).lower() for k in ("missing", "gap", "integrity", "deleted"))
    # T3: erase Anna through the API (DELETE /v1/traces/{id}).
    t0 = time.perf_counter()
    codes = [http.delete(f"/v1/traces/{t}").status_code for t in traces["anna"]]
    res["T3_api_status"] = sorted(set(codes))
    res["T3_erase_ms"] = (time.perf_counter() - t0) * 1000
    res["T3_rows_with_marker"] = {}
    for t in ("spans", "traces", "span_annotations", "trace_annotations", "project_sessions", "span_costs"):
        try:
            n = await c.fetchval(f"SELECT COUNT(*) FROM {t} x WHERE row_to_json(x)::text ILIKE '%anna%'")  # nosec - fixed names
        except asyncpg.UndefinedTableError:
            continue
        res["T3_rows_with_marker"][t] = n
    ids = [t for t in traces["anna"]]
    record = 0
    for t in await c.fetch("SELECT table_name FROM information_schema.tables WHERE table_schema='public'"):
        try:
            record += await c.fetchval(
                f'SELECT COUNT(*) FROM "{t["table_name"]}" x WHERE row_to_json(x)::text ILIKE ANY($1::text[])',  # nosec
                [f"%{i}%" for i in ids])
        except asyncpg.PostgresError:
            pass
    res["T3_record_of_erasure"] = record > 0
    await c.execute("CHECKPOINT")
    res["T3_disk_after_erasure"] = await disk_has(c, "spans")
    await c.execute("VACUUM spans")
    await c.execute("CHECKPOINT")
    res["T3_disk_after_vacuum"] = await disk_has(c, "spans")
    paths = [p for p in json.loads(Path(os.getenv("PHX_OPENAPI", "/dev/null")).read_text() or "{}").get("paths", {})] \
        if os.getenv("PHX_OPENAPI") else []
    res["T4_verification_interface"] = [p for p in paths if any(w in p for w in ("verify", "integrity", "checksum", "chain"))]
    await c.close()
    return res


# ── A plain Postgres audit table ──────────────────────────────────────────


async def audit_table() -> dict:
    a = await asyncpg.connect(ADMIN)
    await a.execute('DROP DATABASE IF EXISTS "zpaper_audit"')
    await a.execute('CREATE DATABASE "zpaper_audit"')
    await a.close()
    c = await asyncpg.connect(ADMIN.rsplit("/", 1)[0] + "/zpaper_audit")
    await c.execute("""
        CREATE TABLE audit_events (id bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(),
                                   agent text NOT NULL, kind text NOT NULL, data jsonb NOT NULL);
        CREATE FUNCTION refuse() RETURNS trigger AS $$ BEGIN RAISE EXCEPTION 'append-only'; END $$ LANGUAGE plpgsql;
        CREATE TRIGGER audit_append_only BEFORE UPDATE OR DELETE ON audit_events FOR EACH ROW EXECUTE FUNCTION refuse();
    """)
    for i in range(300):
        who = (NAME, EMAIL) if i % 6 == 0 else (f"Person {i}", f"p{i}@example.com")
        await c.execute("INSERT INTO audit_events (agent, kind, data) VALUES ('claims-bot', 'decision', $1::jsonb)",
                        json.dumps({"customer": who[0], "email": who[1], "outcome": "approved"}))
    res = {"system": "audit_table", "version": await c.fetchval("SHOW server_version")}
    # The application cannot change rows; a database owner can switch the trigger off.
    try:
        await c.execute("UPDATE audit_events SET data = data WHERE id = 1")
        res["app_update_refused"] = False
    except asyncpg.RaiseError:
        res["app_update_refused"] = True
    await c.execute("ALTER TABLE audit_events DISABLE TRIGGER audit_append_only")
    await c.execute("""UPDATE audit_events SET data = jsonb_set(data, '{outcome}', '"rejected"') WHERE id = 7""")
    await c.execute("DELETE FROM audit_events WHERE id = 9")
    await c.execute("ALTER TABLE audit_events ENABLE TRIGGER audit_append_only")
    res["T1_reported"] = False  # the table has no check: the edited row reads like any other
    res["T1_edit_served"] = (await c.fetchval("SELECT data->>'outcome' FROM audit_events WHERE id = 7")) == "rejected"
    res["T2_reported"] = False
    res["T2_gap_visible"] = (await c.fetchval("SELECT COUNT(*) FROM audit_events WHERE id = 9")) == 0  # only as a gap in ids
    # T3: erasure means switching the trigger off too.
    await c.execute("ALTER TABLE audit_events DISABLE TRIGGER audit_append_only")
    await c.execute("DELETE FROM audit_events WHERE data->>'email' = $1", EMAIL)
    await c.execute("ALTER TABLE audit_events ENABLE TRIGGER audit_append_only")
    res["T3_needs_bypassing_its_own_protection"] = True
    res["T3_rows_with_marker"] = {"audit_events": await c.fetchval(
        "SELECT COUNT(*) FROM audit_events WHERE data::text ILIKE '%anna%'")}
    res["T3_record_of_erasure"] = False
    await c.execute("CHECKPOINT")
    res["T3_disk_after_erasure"] = await disk_has(c, "audit_events")
    await c.execute("VACUUM audit_events")
    await c.execute("CHECKPOINT")
    res["T3_disk_after_vacuum"] = await disk_has(c, "audit_events")
    res["T4_verification_interface"] = []
    await c.close()
    return res


async def main():
    rows = []
    with httpx.Client(base_url=PHX, timeout=60) as http:
        rows.append(await phoenix(http))
        print(rows[-1], flush=True)
    rows.append(await audit_table())
    print(rows[-1], flush=True)
    with OUT.open("w") as f:
        f.write(json.dumps({"type": "environment", "note": "ZizkaDB's answers to the same tests: E1 and E2"}) + "\n")
        for r in rows:
            f.write(json.dumps({"type": "system", **r}, default=str) + "\n")
    print("wrote", OUT)


if __name__ == "__main__":
    asyncio.run(main())
