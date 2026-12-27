#!/usr/bin/env bash
# Langfuse (open source, self-hosted, v3) for E11, with a project and API keys
# created at start (headless initialisation). Keys are generated on this server.
set -euo pipefail
D=/opt/zizkadb-paper/langfuse
mkdir -p "$D" && cd "$D"
# Pinned to the maintained v3 line. v4 (main) takes traces only as
# OpenTelemetry events and stores them differently; E11 is written for v3.
LF_VERSION="${LF_VERSION:-3.227.3}"
curl -fsSL "https://raw.githubusercontent.com/langfuse/langfuse/v$LF_VERSION/docker-compose.yml" -o docker-compose.yml
sed -i -E "s#(langfuse/langfuse(-worker)?):3[[:space:]]*\$#\1:$LF_VERSION#" docker-compose.yml
grep -E "image: .*langfuse" docker-compose.yml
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
# The compose file sets every LANGFUSE_INIT_* to ${VAR:-} under environment,
# which wins over env_file: the keys go in .env, which compose substitutes.
cp keys.env .env
rm -f docker-compose.override.yml
docker compose down -v >/dev/null 2>&1 || true   # a fresh Langfuse, initialised with these keys
docker compose up -d
for i in $(seq 1 120); do
  if curl -sf localhost:3000/api/public/health >/dev/null; then
    # Up is not enough: the project and its keys must exist.
    . ./keys.env
    for j in $(seq 1 60); do
      code=$(curl -s -o /dev/null -w "%{http_code}" -u "$LANGFUSE_INIT_PROJECT_PUBLIC_KEY:$LANGFUSE_INIT_PROJECT_SECRET_KEY" \
        localhost:3000/api/public/projects)
      [ "$code" = 200 ] && { echo "langfuse up, keys accepted"; exit 0; }
      sleep 5
    done
    echo "langfuse up but the keys are rejected ($code)"; exit 1
  fi
  sleep 5
done
echo "langfuse did not start"; docker compose ps; exit 1
