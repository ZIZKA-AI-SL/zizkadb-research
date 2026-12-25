#!/usr/bin/env bash
# Langfuse (open source, self-hosted, v3) for E11, with a project and API keys
# created at start (headless initialisation). Keys are generated on this server.
set -euo pipefail
D=/opt/zizkadb-paper/langfuse
mkdir -p "$D" && cd "$D"
curl -fsSL https://raw.githubusercontent.com/langfuse/langfuse/main/docker-compose.yml -o docker-compose.yml
if [ ! -f keys.env ]; then
  cat > keys.env <<KEYS
LANGFUSE_INIT_ORG_ID=paper-org
LANGFUSE_INIT_ORG_NAME=Paper
LANGFUSE_INIT_PROJECT_ID=paper-project
LANGFUSE_INIT_PROJECT_NAME=paper
LANGFUSE_INIT_PROJECT_PUBLIC_KEY=pk-lf-$(openssl rand -hex 12)
LANGFUSE_INIT_PROJECT_SECRET_KEY=sk-lf-$(openssl rand -hex 12)
LANGFUSE_INIT_USER_EMAIL=paper@example.com
LANGFUSE_INIT_USER_NAME=paper
LANGFUSE_INIT_USER_PASSWORD=$(openssl rand -hex 12)
KEYS
fi
cat > docker-compose.override.yml <<'OVR'
services:
  langfuse-web:
    env_file: [keys.env]
OVR
docker compose up -d
for i in $(seq 1 120); do
  curl -sf localhost:3000/api/public/health >/dev/null && { echo "langfuse up"; exit 0; }
  sleep 5
done
echo "langfuse did not start"; docker compose ps; exit 1
