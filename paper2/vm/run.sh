#!/usr/bin/env bash
# The second paper's server run: E10 at 10 million events, and E11 on Langfuse.
#
# On a fresh Ubuntu 24.04 server (8 vCPU, 32 GB, 100 GB disk), from a clone of
# this repository:
#     sudo bash paper2/vm/run.sh start     install everything, start the run in the background
#     sudo bash paper2/vm/run.sh resume    after E10: fixed ZizkaDB, 10M measured again, then the rest
#     sudo bash paper2/vm/run.sh status    what it is doing now
#     sudo bash paper2/vm/run.sh results   print the results, to copy back
#
# ZizkaDB itself (public) is downloaded at the commit the paper tests.
#
# Nothing leaves the server: Postgres, Redis and the API run on it, the
# Time-Stamping Authority is a local stand-in, and Langfuse runs in Docker
# with keys generated here.
set -euo pipefail

# main + the verifier (#504) and keyword search fixes the experiments found.
ZIZKADB_REF="${ZIZKADB_REF:-caec1c71c8c5091ffa733079998a073e527b366e}"
REPO="https://github.com/ZIZKA-AI-SL/ZizkaDB.git"
HOME_DIR=/opt/zizkadb-paper
PAPER="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"   # this repository's paper2/
export ZIZKADB_SRC="$HOME_DIR/ZizkaDB"
LOG="$HOME_DIR/run.log"
mkdir -p "$HOME_DIR"

step() { echo "[$(date -u +%H:%M:%S)] $*" | tee -a "$LOG"; }

install() {
  step "installing packages"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq docker.io docker-compose-v2 git python3-venv python3-pip openssl curl jq >/dev/null
  systemctl enable --now docker >/dev/null
  git config --global --add safe.directory "*"   # the clones belong to the login user, the run is root
  if [ ! -d "$HOME_DIR/ZizkaDB/.git" ]; then
    git clone -q "$REPO" "$HOME_DIR/ZizkaDB"
  fi
  git -C "$HOME_DIR/ZizkaDB" fetch -q origin "$ZIZKADB_REF" 2>/dev/null || git -C "$HOME_DIR/ZizkaDB" fetch -q origin
  git -C "$HOME_DIR/ZizkaDB" -c advice.detachedHead=false checkout -q "$ZIZKADB_REF"
  step "ZizkaDB at $(git -C "$HOME_DIR/ZizkaDB" rev-parse --short HEAD)"
  python3 -m venv "$HOME_DIR/venv"
  "$HOME_DIR/venv/bin/pip" install -q -r "$HOME_DIR/ZizkaDB/core/requirements.txt" httpx redis
}

services() {
  step "starting Postgres 16 with pgvector, and Redis 7"
  docker rm -f zp-pg zp-redis >/dev/null 2>&1 || true
  docker run -d --name zp-pg -e POSTGRES_PASSWORD=paper -p 127.0.0.1:55433:5432 \
    -v zp-pgdata:/var/lib/postgresql/data --shm-size=2g pgvector/pgvector:pg16 \
    -c shared_buffers=8GB -c max_connections=200 -c work_mem=64MB -c maintenance_work_mem=1GB >/dev/null
  docker run -d --name zp-redis -p 127.0.0.1:56379:6379 redis:7 >/dev/null
  until docker exec zp-pg pg_isready -U postgres >/dev/null 2>&1; do sleep 1; done
  sleep 3
  docker exec zp-pg psql -U postgres -qc "DROP DATABASE IF EXISTS zpaper_e10" -c "CREATE DATABASE zpaper_e10"
  docker exec -i zp-pg psql -U postgres -d zpaper_e10 -q < "$HOME_DIR/ZizkaDB/core/db/schema.sql" >/dev/null

  api
}

api() {
  step "starting the ZizkaDB API at $(git -C "$HOME_DIR/ZizkaDB" rev-parse --short HEAD)"
  pkill -f "uvicorn main:app" || true
  sleep 2
  cd "$HOME_DIR/ZizkaDB/core"
  DATABASE_URL=postgresql://postgres:paper@127.0.0.1:55433/zpaper_e10 REDIS_URL=redis://127.0.0.1:56379/0 \
    ENV=development DEPLOYMENT_MODE=self_hosted EMBEDDINGS_ENABLED=false TZ=UTC \
    nohup "$HOME_DIR/venv/bin/python" -m uvicorn main:app --host 127.0.0.1 --port 8200 --log-level warning \
    > "$HOME_DIR/api.log" 2>&1 &
  until curl -sf localhost:8200/health >/dev/null; do sleep 1; done
}

experiments() {
  cd "$PAPER"
  export PAPER_DSN=postgresql://postgres:paper@127.0.0.1:55433/zpaper_e10 ZIZKADB_URL=http://127.0.0.1:8200 TZ=UTC
  step "E10: growing one agent to 10 million events (about 3 hours), measuring at 100k, 1M and 10M"
  "$HOME_DIR/venv/bin/python" e10_cost.py --sizes 100000,1000000,10000000 >> "$LOG" 2>&1 || step "E10 FAILED"
  after_e10
}

# E10 found the chain check and export reading every remaining event for each
# page (quadratic). resume: the fixed ZizkaDB, the 10M measurement on the
# events already written, then the rest. The events stay.
FIXED_REF="${FIXED_REF:-e0691996a9275d71d2306312a84bfc4e9ca98d69}"
resume() {
  cd "$PAPER"
  export PAPER_DSN=postgresql://postgres:paper@127.0.0.1:55433/zpaper_e10 ZIZKADB_URL=http://127.0.0.1:8200 TZ=UTC
  git -C "$HOME_DIR/ZizkaDB" fetch -q origin "$FIXED_REF" 2>/dev/null || git -C "$HOME_DIR/ZizkaDB" fetch -q origin
  git -C "$HOME_DIR/ZizkaDB" -c advice.detachedHead=false checkout -q "$FIXED_REF"
  api
  cd "$PAPER"
  step "E10 at 10 million events with the fixed chain check and export (about 30 minutes)"
  "$HOME_DIR/venv/bin/python" e10_cost.py --sizes 10000000 --keep --name e10_cost_fixed >> "$LOG" 2>&1 || step "E10 FAILED"
  after_e10
}

after_e10() {
  cd "$PAPER"
  step "E10b: keyword search at 10 million events"
  "$HOME_DIR/venv/bin/python" e10b_search.py >> "$LOG" 2>&1 || step "E10b FAILED"
  step "E11: Langfuse"
  bash "$PAPER/vm/langfuse.sh" >> "$LOG" 2>&1 || step "E11 Langfuse FAILED"
  "$HOME_DIR/venv/bin/python" e11_langfuse.py >> "$LOG" 2>&1 || step "E11 Langfuse FAILED"
  step "ALL DONE: run 'sudo bash paper2/vm/run.sh results'"
}

case "${1:-}" in
  start)
    : > "$LOG"
    install
    services
    step "starting the experiments in the background; this takes 4 to 5 hours"
    nohup bash "$PAPER/vm/run.sh" _experiments >/dev/null 2>&1 &
    step "started. Check with: sudo bash paper2/vm/run.sh status"
    ;;
  _experiments)
    experiments
    ;;
  resume)
    pkill -f "run.sh _experiments" || true
    pkill -f "run.sh _resume" || true
    pkill -f "e10_cost.py|e10b_search.py|e11_langfuse.py|vm/langfuse.sh" || true
    step "resuming with the fixed chain check, in the background"
    nohup bash "$PAPER/vm/run.sh" _resume >/dev/null 2>&1 &
    step "started. Check with: sudo bash paper2/vm/run.sh status"
    ;;
  _resume)
    resume
    ;;
  langfuse)
    pkill -f "run.sh _experiments" || true
    pkill -f "run.sh _resume" || true
    pkill -f "e10_cost.py|e10b_search.py|e11_langfuse.py|vm/langfuse.sh" || true
    step "E11 again: Langfuse with its keys in .env, in the background (about 10 minutes)"
    nohup bash "$PAPER/vm/run.sh" _langfuse >/dev/null 2>&1 &
    step "started. Check with: sudo bash paper2/vm/run.sh status"
    ;;
  _langfuse)
    cd "$PAPER"
    { bash "$PAPER/vm/langfuse.sh" >> "$LOG" 2>&1 && "$HOME_DIR/venv/bin/python" e11_langfuse.py >> "$LOG" 2>&1 \
      && step "LANGFUSE DONE: run 'sudo bash paper2/vm/run.sh results'"; } || step "E11 Langfuse FAILED"
    ;;
  status)
    tail -n 15 "$LOG"
    echo
    docker exec zp-pg psql -U postgres -d zpaper_e10 -tAc \
      "SELECT 'events written so far: ' || to_char(COUNT(*), 'FM999,999,999') FROM events" 2>/dev/null || true
    df -h / | tail -1 | awk '{print "disk used: " $3 " of " $2}'
    ;;
  results)
    cd "$PAPER/results"
    for f in e10_cost.jsonl e10_cost_fixed.jsonl e10b_search.jsonl e11_langfuse.jsonl; do
      [ -f "$f" ] && { echo "=== $f"; cat "$f"; }
    done
    ;;
  *)
    echo "usage: sudo bash paper2/vm/run.sh start | resume | langfuse | status | results"
    exit 2
    ;;
esac
