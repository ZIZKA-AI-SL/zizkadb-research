"""E8: how fast does access end when the identity provider removes someone? (Enterprise)

The Enterprise API runs in this process (ASGI) against its own database, with
SCIM on. For each trial a person is provisioned through SCIM, given a role by a
group, and signed in (a dashboard session). Their session makes requests in a
loop. The identity provider then deactivates them (PATCH active=false, as Entra
ID sends it) or removes them from their only group. Measured: whether any
request after the SCIM call returned was still served, and the time from the
provider's call to the first refused request.

    python e8_access_revocation.py /path/to/zizkadb-enterprise [trials]
Needs PAPER_ADMIN_DSN (a Postgres to create the database in) and PAPER_REDIS_ENT.
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import sys
import time
import uuid
from pathlib import Path

ENT = Path(sys.argv[1]).resolve()
TRIALS = int(sys.argv[2]) if len(sys.argv) > 2 else 100
ADMIN = os.getenv("PAPER_ADMIN_DSN", "postgresql://postgres@127.0.0.1:55433/postgres")
DB = "zpaper_e8"
TOKEN = "scim-paper-token-" + "x" * 40

os.environ.update({
    "DATABASE_URL": ADMIN.rsplit("/", 1)[0] + "/" + DB, "REDIS_URL": os.getenv("PAPER_REDIS_ENT", "redis://127.0.0.1:56379/5"),
    "ENV": "development", "SCIM_TOKEN": TOKEN, "INSTALLATION_MODE": "single", "FEATURE_SEMANTIC_SEARCH": "false",
    "OIDC_ROLE_GROUPS": json.dumps({"owner": ["zdb-owners"], "member": ["zdb-members"]}),
    "BACKGROUND_JOBS": "false", "TZ": "UTC",
})
sys.path.insert(0, str(ENT / "api"))

import asyncpg  # noqa: E402
import httpx  # noqa: E402

PATCH = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


async def main():
    admin = await asyncpg.connect(ADMIN)
    await admin.execute(f'DROP DATABASE IF EXISTS "{DB}"')
    await admin.execute(f'CREATE DATABASE "{DB}"')
    await admin.close()

    from app.db import connection
    from app.domains.auth.service import issue_session
    from app.main import app

    await connection.init_db()  # development mode runs the migrations
    pool = connection.get_pool()
    tenant = str(await pool.fetchval("INSERT INTO tenants (name) VALUES ('Acme') RETURNING tenant_id"))
    await pool.execute("INSERT INTO users (email, tenant_id, role) VALUES ('owner@acme.example', $1, 'owner')", tenant)

    scim_h = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/scim+json"}
    results = {"deactivate": [], "leave_group": []}
    served_after = {"deactivate": 0, "leave_group": 0}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        members = (await c.post("/scim/v2/Groups", headers=scim_h, json={"displayName": "zdb-members"})).json()
        for i in range(TRIALS):
            how = "deactivate" if i % 2 == 0 else "leave_group"
            u = (await c.post("/scim/v2/Users", headers=scim_h,
                              json={"userName": f"p{i}-{uuid.uuid4().hex[:6]}@acme.example", "active": True})).json()
            await c.patch(f"/scim/v2/Groups/{members['id']}", headers=scim_h,
                          json={"schemas": [PATCH], "Operations": [{"op": "add", "path": "members", "value": [{"value": u["id"]}]}]})
            row = await pool.fetchrow("SELECT email, session_epoch FROM users WHERE user_id = $1::uuid", u["id"])
            session = issue_session(u["id"], row["email"], tenant, row["session_epoch"])["access_token"]
            dash = {"Authorization": f"Bearer {session}"}
            assert (await c.get("/v1/team", headers=dash)).status_code == 200

            done = asyncio.Event()
            refused_at: list[float] = []
            served_after_call = 0
            call_returned: list[float] = []

            async def user_loop():
                nonlocal served_after_call
                while not done.is_set():
                    started = time.perf_counter()
                    r = await c.get("/v1/team", headers=dash)
                    t = time.perf_counter()
                    if r.status_code == 401:
                        refused_at.append(t)
                        done.set()
                        return
                    # Served although it started after the provider's call had returned.
                    if call_returned and started > call_returned[0]:
                        served_after_call += 1

            loop = asyncio.create_task(user_loop())
            await asyncio.sleep(0.02)
            t0 = time.perf_counter()
            if how == "deactivate":
                r = await c.patch(f"/scim/v2/Users/{u['id']}", headers=scim_h,
                                  json={"schemas": [PATCH], "Operations": [{"op": "Replace", "path": "active", "value": "False"}]})
            else:
                r = await c.patch(f"/scim/v2/Groups/{members['id']}", headers=scim_h,
                                  json={"schemas": [PATCH], "Operations": [{"op": "remove", "path": f'members[value eq "{u["id"]}"]'}]})
            call_returned.append(time.perf_counter())
            assert r.status_code == 200, r.text
            await asyncio.wait_for(loop, 10)
            results[how].append((refused_at[0] - t0) * 1000)
            served_after[how] += served_after_call

    rows = []
    for how, ms in results.items():
        rows.append({"type": "e8", "change": how, "trials": len(ms), "served_requests_started_after_scim_call": served_after[how],
                     "ms_to_refusal_p50": statistics.median(ms), "ms_to_refusal_p95": sorted(ms)[int(0.95 * len(ms))],
                     "ms_to_refusal_max": max(ms)})
        print(rows[-1])
    commit = __import__("subprocess").run(["git", "-C", str(ENT), "rev-parse", "--short", "HEAD"],
                                         capture_output=True, text=True).stdout.strip()
    out = Path(__file__).resolve().parent / "results" / "e8_access_revocation.jsonl"
    with out.open("w") as f:
        f.write(json.dumps({"type": "environment", "edition": "enterprise", "enterprise_commit": commit,
                            "transport": "in-process ASGI (no network)"}) + "\n")
        for r in rows:
            f.write(json.dumps(r) + "\n")
    print("wrote", out)
    await connection.close_db()


if __name__ == "__main__":
    asyncio.run(main())
