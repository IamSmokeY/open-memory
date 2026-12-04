#!/usr/bin/env bash
set -euo pipefail
: "${OPENAI_API_KEY:?Set an OpenAI key for this opt-in benchmark}"
root=$(cd "$(dirname "$0")/.." && pwd)
export POSTGRES_PASSWORD
POSTGRES_PASSWORD=$(openssl rand -hex 24)
container=$(docker run -d --rm -p 127.0.0.1::5432 -e POSTGRES_PASSWORD -e POSTGRES_DB=benchmark pgvector/pgvector:pg17)
trap 'docker stop "$container" >/dev/null' EXIT
for ((i=0;i<60;i++)); do
  if docker exec "$container" pg_isready -h 127.0.0.1 -q; then break; fi
  sleep 1
done
export BENCHMARK_PORT
BENCHMARK_PORT=$(docker port "$container" 5432/tcp | cut -d: -f2)
uv run --locked --project "$root/backend" python "$root/benchmarks/live_embeddings.py"
