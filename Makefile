# ==============================================================================
# ALBA ONE — Root Makefile
# Full-stack local demo (Step 11):
#   make up            web+api+worker+migrate+pg+redis+all 22 MCP (demo/fake)
#   make up-core|up-domain|up-external   smaller MCP profile
#   make smoke         curl api health + web /ja + one MCP endpoint
#   make logs / make down / make down-volumes (destructive: drops demo data)
# Production-like hardening shape (needs infra/.env.prod, see compose header):
#   make up-prod-like / make smoke-prod-like / make down-prod-like
# Legacy MCP-only aliases: make mcp-up PROFILE=core, make mcp-down
# ==============================================================================
PROFILE ?= core
COMPOSE := docker compose -f infra/docker-compose.yml
COMPOSE_PROD := docker compose -f infra/docker-compose.prod-like.yml
API_URL ?= http://localhost:8000
WEB_URL ?= http://localhost:3000

.PHONY: up up-core up-domain up-external down down-volumes ps logs smoke \
        up-prod-like down-prod-like smoke-prod-like config check-images \
        mcp-up mcp-down lint typecheck test eval-mcp verify

up:
	$(COMPOSE) --profile all up --build -d
	@echo "web $(WEB_URL)/ja  api $(API_URL)/api/v1/health  (demo/fake mode, synthetic seed)"

up-core:
	$(COMPOSE) --profile core up --build -d

up-domain:
	$(COMPOSE) --profile domain up --build -d

up-external:
	$(COMPOSE) --profile external up --build -d

down:
	$(COMPOSE) --profile all down

down-volumes:
	$(COMPOSE) --profile all down -v

ps:
	$(COMPOSE) --profile all ps

logs:
	$(COMPOSE) --profile all logs -f --tail=100

smoke:
	@echo "== api health"; curl -fsS $(API_URL)/api/v1/health; echo
	@echo "== web /ja"; curl -fsS -o /dev/null -w "%{http_code}\n" $(WEB_URL)/ja
	@echo "== mcp knowledge_base (401 without token = up + auth enforced)"; \
	  code=$$(curl -s -o /dev/null -w "%{http_code}" http://localhost:8101/mcp); \
	  echo "HTTP $$code"; test "$$code" = "401"
	@echo "smoke OK"

up-prod-like:
	@test -f infra/.env.prod || echo "WARNING: infra/.env.prod missing — copy .env.example, fill real values; startup checks fail closed with placeholders"
	$(COMPOSE_PROD) --profile external up --build -d

down-prod-like:
	$(COMPOSE_PROD) --profile external down

smoke-prod-like:
	@echo "== caddy https (internal CA, -k)"; curl -kfsS -o /dev/null -w "%{http_code}\n" https://localhost:8443/ja
	@echo "smoke-prod-like OK"

config:
	$(COMPOSE) --profile all config -q && echo "dev compose config OK"
	$(COMPOSE_PROD) --profile external config -q && echo "prod-like compose config OK"

check-images:
	./ci/scripts/check_images.sh

mcp-up:
	$(COMPOSE) --profile $(PROFILE) up --build -d

mcp-down:
	$(COMPOSE) --profile all down

lint:
	uv run ruff check .
	uv run ruff format --check .

typecheck:
	uv run mypy apps/api/src

test:
	PYTHONPATH="apps/api/src:." uv run pytest apps/api/tests -v

eval-mcp:
	PYTHONPATH="apps/api/src:." uv run python -m evals.mcp.run_all --allow-draft --out evals/reports

verify:
	./scripts/verify_local.sh
