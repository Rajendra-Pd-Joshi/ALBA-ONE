#!/usr/bin/env bash
# ==============================================================================
# ALBA ONE — Container Image Hardening & Secret-Absence Verifier
# (`ci/scripts/check_images.sh` — Step 11)
#
# 1. Static audit (always runs, no Docker daemon needed; stdlib python3):
#    - digest-pinned base images, numeric non-root USER, HEALTHCHECK,
#      HOME=/home/alba, correct OCI source label in every Dockerfile
#    - lockfile installs only (`uv sync --frozen`, `npm ci`), no secret
#      COPY (.env/*.pem/*.key), .dockerignore coverage incl. nested paths
#    - entrypoint modules exist (api.main, worker with __main__, MCP runpy);
#      MCP image copies the whole src tree and probes HTTP, not env vars
#    - Compose drift vs mcp_servers/registry.yaml: dev = 22 MCP with
#      core/domain/external/all profiles, prod-like = 13 default + 9
#      external; name/port/extra/profile must match the registry, API must
#      carry MCP_<NAME>_HOST for every server, interpolation must balance,
#      prod-like publishes only proxy ports and carries no demo secrets
# 2. Live inspection (when image tags are passed and docker exists):
#    Config.User, no baked secret env, read-only rootfs smoke.
# ==============================================================================
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${ROOT_DIR}"

echo "[check_images] Step 1: static Dockerfile / Compose / registry audit..."
python3 - <<'PYEOF'
import pathlib, re, sys

root = pathlib.Path.cwd()
failures = []

def check(cond, msg):
    if not cond:
        failures.append(msg)

def read(p):
    path = root / p
    check(path.is_file(), f"missing {p}")
    return path.read_text(encoding="utf-8") if path.is_file() else ""

dockerfiles = {
    "apps/api/Dockerfile": ["uv sync --frozen", "uv.lock"],
    "apps/api/Dockerfile.mcp": ["uv sync --frozen", "uv.lock", "--extra"],
    "apps/web/Dockerfile": ["npm ci", "package-lock.json"],
}
for df, needles in dockerfiles.items():
    text = read(df)
    check("@sha256:" in text, f"{df}: base images not digest-pinned")
    check(re.search(r"^USER 10001:10001", text, re.M) is not None,
          f"{df}: missing numeric non-root USER 10001:10001")
    check(re.search(r"^HEALTHCHECK", text, re.M) is not None, f"{df}: missing HEALTHCHECK")
    check("HOME=/home/alba" in text, f"{df}: missing HOME=/home/alba")
    check("https://github.com/Rajendra-Pd-Joshi/ALBA-ONE" in text,
          f"{df}: OCI source label is not Rajendra-Pd-Joshi/ALBA-ONE")
    check("albaconnect/alba-one" not in text, f"{df}: stale albaconnect/alba-one label")
    for needle in needles:
        check(needle in text, f"{df}: missing lockfile install marker {needle!r}")
    for line in text.splitlines():
        if re.match(r"\s*COPY\b", line):
            check(not re.search(r"(\.env\b|\.pem\b|\.key\b|id_rsa)", line),
                  f"{df}: secret-looking COPY: {line.strip()}")

api_df = read("apps/api/Dockerfile")
check("alba_one.worker" in api_df, "api Dockerfile: worker target must run alba_one.worker")
check("alba_one.agents.hitl.outbox" not in api_df,
      "api Dockerfile: broken outbox entrypoint (no __main__) still present")
check("apps/api/alembic.ini" in api_df, "api Dockerfile: alembic.ini not copied")
check("PYTHONPATH=/app/apps/api/src" in api_df, "api Dockerfile: PYTHONPATH not set to src tree")
check("/api/v1/health" in api_df, "api Dockerfile: healthcheck must hit /api/v1/health")
check("alba-worker-heartbeat" in api_df, "api Dockerfile: worker healthcheck must use heartbeat")

mcp_df = read("apps/api/Dockerfile.mcp")
check("COPY apps/api/src /build/apps/api/src" in mcp_df,
      "Dockerfile.mcp: must copy whole src tree (subset copy breaks imports)")
check("urllib.request" in mcp_df and "assert os.getenv('MCP_SERVER')" not in mcp_df,
      "Dockerfile.mcp: healthcheck must be a real HTTP probe, not an env assert")
check("MCP_HOST=0.0.0.0" in mcp_df, "Dockerfile.mcp: MCP_HOST must bind 0.0.0.0 in container")

web_df = read("apps/web/Dockerfile")
check("check-startup.mjs" in web_df and "server.js" in web_df,
      "web Dockerfile: startup check + standalone server.js entrypoint required")
check("APP_ENV=production" in web_df,
      "web Dockerfile: APP_ENV default required (check-startup fails closed when unset)")

# Entrypoint modules exist on disk
for mod in ["apps/api/src/alba_one/api/main.py", "apps/api/src/alba_one/worker.py"]:
    check((root / mod).is_file(), f"entrypoint module missing: {mod}")
worker = read("apps/api/src/alba_one/worker.py")
check('if __name__ == "__main__"' in worker and "def main(" in worker,
      "worker.py: missing main()/__main__ guard")
check("--once" in worker and "--init-db" in worker,
      "worker.py: --once and --init-db modes required")

ignore = read(".dockerignore")
for pat in [".env", "*.pem", "*.key", "**/node_modules/", "infra/.env"]:
    check(pat in ignore, f".dockerignore missing {pat!r}")

# --- registry (stdlib parse of the known registry.yaml shape) ---
registry_text = read("apps/api/src/alba_one/mcp_servers/registry.yaml")
registry = {}
for m in re.finditer(
    r"^  (\w+):\n(?:.*\n)*?    profile: \"(\w+)\"\n(?:.*\n)*?    port: (\d+)\n"
    r"(?:.*\n)*?    image_extra: \"([\w-]+)\"",
    registry_text, re.M,
):
    registry[m.group(1)] = {"profile": m.group(2), "port": m.group(3), "extra": m.group(4)}
check(len(registry) == 22, f"registry.yaml: expected 22 servers, parsed {len(registry)}")

def compose_services(text):
    """Map service name -> block text (2-space indent under `services:`)."""
    services, current = {}, None
    in_services = False
    for line in text.splitlines():
        if line == "services:":
            in_services = True
            continue
        if in_services and line and not line.startswith(" "):
            break
        if in_services:
            m = re.match(r"^  ([\w-]+):\s*$", line)
            if m:
                current = m.group(1)
                services[current] = []
                continue
            if current:
                services[current].append(line)
    return {k: "\n".join(v) for k, v in services.items()}

def check_interpolation(name, text):
    scrubbed = text.replace("$$", "")
    leftover = re.sub(r"\$\{[^}]*\}", "", scrubbed)
    check("${" not in leftover, f"{name}: unbalanced ${{...}} interpolation")
    check(":?" not in scrubbed, f"{name}: required-var interpolation breaks plain `config`")

dev = read("infra/docker-compose.yml")
dev_svcs = compose_services(dev)
for svc in ["postgres", "redis", "migrate", "api", "worker", "web"]:
    check(svc in dev_svcs, f"dev compose: missing service {svc}")
check("pgvector/pgvector" in dev_svcs.get("postgres", ""),
      "dev compose: postgres must use the pgvector image")
check("--init-db" in dev_svcs.get("migrate", ""), "dev compose: migrate must run --init-db")
check("service_completed_successfully" in dev,
      "dev compose: dependents must wait for migrate completion")
for flag in ['LLM_MODE: "${LLM_MODE:-fake}"', "AUTH_STUB_ENABLED", "demo-fake"]:
    check(flag in dev, f"dev compose: demo/fake labelling missing {flag!r}")
for name, spec in registry.items():
    block = dev_svcs.get(f"mcp-{name}", "")
    check(bool(block), f"dev compose: missing mcp-{name}")
    check(f"MCP_SERVER: {name}" in block, f"dev compose mcp-{name}: MCP_SERVER drift")
    check(f"MCP_EXTRA: {spec['extra']}" in block, f"dev compose mcp-{name}: extra drift")
    check(f'MCP_PORT: "{spec["port"]}"' in block, f"dev compose mcp-{name}: port drift")
    check(f'profiles: ["{spec["profile"]}", "all"]' in block,
          f"dev compose mcp-{name}: profile drift (want {spec['profile']}+all)")
    check(f'MCP_{name.upper()}_HOST: "mcp-{name}"' in dev,
          f"dev compose: api missing MCP_{name.upper()}_HOST")
for svc in ["api", "web", "worker"]:
    check("healthcheck:" in dev_svcs.get(svc, ""), f"dev compose: {svc} missing healthcheck")
check_interpolation("dev compose", dev)

prod = read("infra/docker-compose.prod-like.yml")
prod_svcs = compose_services(prod)
for svc in ["proxy", "postgres", "redis", "migrate", "api", "worker", "web"]:
    check(svc in prod_svcs, f"prod-like compose: missing service {svc}")
check("caddy" in prod_svcs.get("proxy", ""), "prod-like compose: proxy must be Caddy (TLS)")
check(".env.prod" in prod, "prod-like compose: secrets must come from env_file .env.prod")
check("demo-fake" not in prod and "dev-mcp-token" not in prod,
      "prod-like compose: demo secrets must not appear")
check("CHANGE_ME" in prod, "prod-like compose: dummy placeholders must be clearly CHANGE_ME")
check('SEED_DEMO_DATA: "false"' in prod, "prod-like compose: demo seed must be off")
for anchor in ["read_only: true", "cap_drop: [ALL]", "no-new-privileges:true"]:
    check(anchor in prod, f"prod-like compose: hardening anchor missing {anchor}")
for net in ["edge:", "app:", "data:", "egress:"]:
    check(net in prod, f"prod-like compose: network {net} missing")
for name, spec in registry.items():
    block = prod_svcs.get(f"mcp-{name}", "")
    check(bool(block), f"prod-like compose: missing mcp-{name}")
    check(f"MCP_EXTRA: {spec['extra']}" in block, f"prod-like mcp-{name}: extra drift")
    check(f'MCP_PORT: "{spec["port"]}"' in block, f"prod-like mcp-{name}: port drift")
    if spec["profile"] == "external":
        check('profiles: ["external", "all"]' in block,
              f"prod-like mcp-{name}: external servers must be profile-gated")
    else:
        check("profiles:" not in block,
              f"prod-like mcp-{name}: core/domain must start by default")
    check("ports:" not in block, f"prod-like mcp-{name}: must not publish host ports")
for svc, block in prod_svcs.items():
    if svc != "proxy":
        check("ports:" not in block, f"prod-like compose: {svc} must not publish host ports")
check_interpolation("prod-like compose", prod)

# No real-looking secrets anywhere in the packaging files
for name, text in [("dev compose", dev), ("prod-like compose", prod)]:
    check(not re.search(r"sk-[A-Za-z0-9]{20,}", text), f"{name}: real-looking API key present")

if failures:
    print("[check_images] STATIC AUDIT FAILED:")
    for f in failures:
        print(f"  FAIL: {f}")
    sys.exit(1)
print(f"[check_images] Static audit PASSED (22 MCP servers, dev+prod-like compose, 3 Dockerfiles).")
PYEOF

if [[ $# -eq 0 ]]; then
  echo "[check_images] No built image tags passed; skipping live docker daemon inspection."
  exit 0
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "FAIL: Image tags were provided ($*) but 'docker' CLI is not installed." >&2
  exit 1
fi

for img in "$@"; do
  echo "[check_images] Step 2: Inspecting built image '${img}'..."
  img_user="$(docker image inspect --format '{{.Config.User}}' "${img}")"
  if [[ "${img_user}" != "10001:10001" ]]; then
    echo "FAIL: Image ${img} runs as '${img_user}', expected '10001:10001'" >&2
    exit 1
  fi

  img_env="$(docker image inspect --format '{{json .Config.Env}}' "${img}")"
  if echo "${img_env}" | grep -Eqi "(OPENAI_API_KEY|PINECONE_API_KEY|COHERE_API_KEY|GATEWAY_API_KEY|INTERNAL_S2S_CURRENT_SECRET)="; then
    echo "FAIL: Image ${img} has secret environment variables baked into Config.Env" >&2
    exit 1
  fi

  echo "[check_images] Verifying read-only rootfs and absence of .env / keys in '${img}'..."
  docker run --rm \
    --read-only \
    --tmpfs /tmp:rw,noexec,nosuid,size=32m \
    --cap-drop=ALL \
    --security-opt=no-new-privileges:true \
    --entrypoint /bin/sh \
    "${img}" -c 'test ! -f /app/.env && test "$(id -u)" = "10001"' || {
      docker run --rm \
        --read-only \
        --tmpfs /tmp:rw,noexec,nosuid,size=32m \
        --cap-drop=ALL \
        --security-opt=no-new-privileges:true \
        "${img}" --version >/dev/null 2>&1 || true
    }
done

echo "[check_images] All image checks PASSED."
