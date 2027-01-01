# Experiments for "An Agent-Native Compliance Database"

Scripts and raw results for the second paper: every core feature of ZizkaDB, tested against the EU AI Act, DORA and GDPR.

**Paper:** Talpur, M. A. A. (2026). *An Agent-Native Compliance Database: Verifiable Records, Erasure and Oversight for AI Agents under the EU AI Act, DORA and GDPR* (Version 1.0). Zenodo. [doi:10.5281/zenodo.25772018](https://doi.org/10.5281/zenodo.25772018), also on arXiv as [arXiv:2612.49247](https://arxiv.org/abs/2612.49247). The same scripts and results are archived there as `experiment-kit.zip`. The first paper's experiments are in [`scripts/paper`](https://github.com/ZIZKA-AI-SL/ZizkaDB/tree/main/scripts/paper) of the ZizkaDB repository.

| Script | Experiment | Edition |
|---|---|---|
| `e1_tamper.py` | E1: 17 kinds of change made directly in Postgres, each checked by the server, by the offline verifier, and by the verifier with an export the auditor kept | Open source |
| `e2_erasure.py` | E2: after erasing one person, a search of every place their data could remain: rows, search, vectors, Redis, logs, database files, WAL, exports, backups | Open source (semantic search on) |
| `e10_cost.py` | E10 and E3: write latency and throughput, storage, server check, export, and the offline check with networking disabled, at 10k, 100k and 1M events | Open source |
| `e10b_search.py` | E10: keyword search latency by how many events a query matches | Open source |
| `e4_e5_causal_state.py` | E4: `why()` and impact against known cause trees. E5: `at(t)` against a known sequence of state changes | Open source |
| `e6_e9_oversight_drift.py` | E6: suspension through the SDK, reviews and automation-bias signals. E9: behavior change with known injected changes | Open source |
| `e7_incident_clocks.py` | E7: every incident deadline against the latest moment the law allows, for every hour of two years | Managed cloud (pure function) |
| `e8_access_revocation.py` | E8: time from SCIM deprovisioning to the first refused request | Enterprise (in process) |
| `e11_compare.py` | E11: the same questions for Arize Phoenix and a plain Postgres audit table | Other systems |
| `e11_langfuse.py`, `vm/` | E11 on Langfuse, and the server run (see below) | Other systems |
| `common.py` | The shared harness: API client, seeding, exports, both verifiers | |
| `embed_server.py` | A deterministic stand-in for an embedding model, for E2 | |

`results/` holds one JSONL file per experiment. Its first line records the version, commit, machine and parameters. `e7_incident_clocks_before_fix.jsonl` is E7 on the code before the DORA final-report fix.

## Reproduce

You need a checkout of [ZizkaDB](https://github.com/ZIZKA-AI-SL/ZizkaDB) at the tested commit (`caec1c7`), named by `ZIZKADB_SRC`; PostgreSQL 16 with pgvector; Redis 7; and that checkout's API started with `ENV=development` (which accepts the development key). Each experiment expects a fresh database. Self-hosted runs one agent, so run each script against its own server, or reset between them.

```bash
git clone https://github.com/ZIZKA-AI-SL/ZizkaDB.git && git -C ZizkaDB checkout caec1c7
export ZIZKADB_SRC=$PWD/ZizkaDB
# Postgres at $PAPER_DSN, the API at $ZIZKADB_URL (default http://127.0.0.1:8200)
python e1_tamper.py --events 1000 --tail 25 --trials 100 --seed 42
python e4_e5_causal_state.py
python e6_e9_oversight_drift.py 20
python e10_cost.py --sizes 10000,100000,1000000 && python e10b_search.py

# E2: the API with EMBEDDINGS_ENABLED=true EMBEDDINGS_PROVIDER=local
#     LOCAL_EMBEDDINGS_URL=http://127.0.0.1:8319/v1, its embed worker, and:
python embed_server.py 8319 &
PGBIN=/path/to/postgres/bin LOCAL_EMBEDDINGS_MODEL=hash-384 python e2_erasure.py

# E7 and E8 need checkouts of the cloud and Enterprise repositories:
python e7_incident_clocks.py /path/to/zizkadb-cloud
python e8_access_revocation.py /path/to/zizkadb-enterprise 200

# E11: Arize Phoenix served on :6006 with PHOENIX_SQL_DATABASE_URL pointing at Postgres
PHX_OPENAPI=phoenix-openapi.json python e11_compare.py
```

## The server run (10 million events, and Langfuse)

`vm/run.sh` sets up a fresh Ubuntu 24.04 server with Postgres, Redis, ZizkaDB at the tested commit and Langfuse. It then runs E10 up to 10 million events, the keyword-search measurement and E11 on Langfuse:

```bash
sudo bash paper2/vm/run.sh start     # 4 to 5 hours, in the background
sudo bash paper2/vm/run.sh status
sudo bash paper2/vm/run.sh results
```

E1 and E2 change the database directly. Run them only against a throwaway database.
