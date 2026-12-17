#!/usr/bin/env bash
# Step 9 real-API e2e harness: backend (labelled fake/local modes, seeded
# synthetic demo DB on temp SQLite) + Next production build + Playwright.
# No live/paid calls. PYTHON_BIN must have backend deps installed.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
WEB="$ROOT/apps/web"
PYTHON_BIN="${PYTHON_BIN:-python3}"
TMP="$(mktemp -d)"
export APP_ENV=test AUTH_STUB_ENABLED=true WEB_AUTH_MODE=dev_stub
export MAIN_MODEL=gpt-4o-2024-08-06 JUDGE_MODEL=gpt-4o-2024-08-06
export EVAL_JUDGE_MODEL=claude-3-5-sonnet-20241022
export EMBEDDING_MODEL=text-embedding-3-large EMBEDDING_DIMENSIONS=1536
export GATEWAY_BASE_URL=https://api.portkey.ai/v1 GATEWAY_API_KEY=test OPENAI_API_KEY=test
export PINECONE_API_KEY=test PINECONE_INDEX_NAME=alba-one-kb COHERE_API_KEY=test
export REDIS_URL=memory:// AWS_REGION=ap-northeast-1 BEDROCK_GUARDRAIL_ID=gr-test BEDROCK_GUARDRAIL_VERSION=1
export MEM0_API_KEY=test LANGSMITH_API_KEY=test LANGSMITH_TRACING=false
export MEMORY_MODE=local_db MCP_TRANSPORT_MODE=in_process_test SEED_DEMO_DATA_ON_STARTUP=true
export DATABASE_URL="sqlite+aiosqlite:///$TMP/e2e.db"
export FASTAPI_INTERNAL_URL=http://127.0.0.1:8000 NEXT_PUBLIC_USE_MOCKS=false
export SESSION_SECRET=e2e-local-secret-labelled
cleanup() {
  [ -n "${API_PID:-}" ] && kill -TERM -"$API_PID" 2>/dev/null || true
  [ -n "${WEB_PID:-}" ] && kill -TERM -"$WEB_PID" 2>/dev/null || true
  rm -rf "$TMP"
}
trap cleanup EXIT
cd "$WEB"
npm run build
setsid bash -c 'cd "$1" && PYTHONPATH=apps/api/src:. exec "$2" -m uvicorn alba_one.api.main:app --host 127.0.0.1 --port 8000' _ "$ROOT" "$PYTHON_BIN" >"$TMP/api.log" 2>&1 &
API_PID=$!
setsid npm run start >"$TMP/web.log" 2>&1 &
WEB_PID=$!
for url in http://127.0.0.1:8000/health http://127.0.0.1:3000/ja/login; do
  for i in $(seq 1 60); do curl -fsS "$url" >/dev/null 2>&1 && break; sleep 1; done
  curl -fsS "$url" >/dev/null || { echo "FAILED waiting $url"; tail -50 "$TMP/api.log" "$TMP/web.log"; exit 1; }
done
./node_modules/.bin/playwright test --project=e2e
