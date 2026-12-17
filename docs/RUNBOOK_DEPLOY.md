# ALBA ONE — Deployment Runbook (`docs/RUNBOOK_DEPLOY.md`)

Repo: `Rajendra-Pd-Joshi/ALBA-ONE`. Step 11 packaging — **nothing here
has been executed against a real host, cluster, or cloud account.**
Options and Step 12 gates: [`docs/DEPLOYMENT.md`](DEPLOYMENT.md).
Artifact map: [`deploy/README.md`](../deploy/README.md). Env contract:
[`.env.example`](../.env.example). Key rotation:
[`deploy/runbooks/key-rotation.md`](../deploy/runbooks/key-rotation.md).

Golden rules for every path:

- Fake modes (`*_MODE=fake`, `VECTOR_STORE_MODE=local`, auth stub) are
  a labelled demo posture with `APP_ENV=development` only.
  `staging`/`production` refuse to boot with them
  (`core/startup_checks.py`) — that refusal is correct, do not work
  around it.
- Real secrets enter via secure entry / secret manager / GitHub secret
  settings only. Never in git, never in chat, never in an image.
- Record the image tag being deployed and the previous known-good tag
  before every deploy; rollback needs the old tag.

## 1. Preflight (both paths)

```bash
git status            # clean tree, known commit
cp .env.example .env  # then edit: demo defaults OR full live contract
bash ci/scripts/check_images.sh   # Dockerfile hardening audit
```

For a live staging/production env, walk the PROD CHECKLIST at the top
of `.env.example` line by line. The API will list **every** violation
at boot if you missed one — read the full list, fix all, restart.

Smoke tests used after every deploy (adjust host/port):

```bash
curl -fsS https://<host>/api/v1/health        # liveness
curl -fsS https://<host>/api/v1/health/deep   # config warnings, spans
curl -fsSI https://<host>/ja                  # web app responds
# then in a browser: log in via OIDC (or dev stub on a fake demo),
# run one decision end-to-end, confirm human-approval step appears,
# confirm the decision survives an api restart (DB-backed state).
```

## 2. Option A — single-host Docker Compose

### 2.1 First deploy (fake demo)

```bash
# On the host (Docker + compose plugin installed, domain DNS -> host):
git clone https://github.com/Rajendra-Pd-Joshi/ALBA-ONE.git
cd ALBA-ONE
cp .env.example .env
# Demo defaults are fine as-is: APP_ENV=development, fake modes,
# AUTH_STUB_ENABLED=true, synthetic data. Label it a demo publicly.
docker compose -f infra/docker-compose.yml --profile core up -d --build
docker compose -f infra/docker-compose.yml ps
curl -fsS http://127.0.0.1:8000/api/v1/health
```

Profiles: `core` (5 MCP servers) is the sane demo; `domain`,
`external`, `all` add the rest (22 total, ports 8101–8122). The
hardened stack is `infra/docker-compose.prod-like.yml` (Caddy edge on
8443/8080, web+api+worker+MCP, network segmentation); it reads
`infra/.env.prod` (override: `ALBA_PROD_ENV_FILE`) — create it from
`.env.example` with host-appropriate values (real `SESSION_SECRET`,
`WEB_BASE_URL`, CORS origin for your domain even in demo mode).

### 2.2 Migrate and seed

Postgres schema is Alembic-managed (`apps/api/alembic/`, revisions
0001–0008 incl. pgvector). `DATABASE_URL` drives both the API and
Alembic (`apps/api/alembic/env.py`). SQLite local/test auto-creates;
Postgres never does.

```bash
# Against the compose Postgres (from host, DATABASE_URL pointing at it):
uv run alembic -c apps/api/alembic.ini upgrade head
uv run alembic -c apps/api/alembic.ini current   # verify revision
```

Synthetic seed: `SEED_DEMO_DATA_ON_STARTUP=true` loads the labelled
demo KB idempotently; `infra/seed/*.sql` runs via the Postgres
initdb mount on first volume creation only. Real tenant data instead
of seed is a Step 12 decision — do not improvise it here.

### 2.3 Going live on the same host

Flip the whole contract at once (partial flips fail startup checks by
design): `APP_ENV=staging`, all `*_MODE=live`,
`VECTOR_STORE_MODE=pgvector` (or `pinecone` + key),
`MCP_TRANSPORT_MODE=streamable_http`, `AUTH_STUB_ENABLED=false`, real
OIDC issuer/audience/JWKS + web client, real provider keys with spend
caps, `DATABASE_URL` with `sslmode=verify-full`, `REDIS_URL=rediss://`
with auth, real Bedrock guardrail ID/version (Standard tier),
`NEXT_PUBLIC_USE_MOCKS=false`, `WEB_AUTH_MODE` unset. On a single host
this means terminating TLS for Postgres/Redis too, or accepting that
the host stays a labelled demo — do not weaken startup checks to
split the difference.

### 2.4 Updates and rollback (compose)

Manual: `git fetch && git checkout <sha-or-tag> && docker compose -f
infra/docker-compose.prod-like.yml up -d --build`, then smoke tests.
Via CD once enabled (`vars.DEPLOY_ENABLED=true`,
`vars.DEPLOY_METHOD=compose-ssh`, `secrets.DEPLOY_SSH_*`,
`vars.DEPLOY_PATH`): push to `main` deploys staging; rollback =
Actions → ALBA ONE CD → Run workflow with `rollback_image_tag` set to
the previous tag/sha (the SSH script checks out that ref and rebuilds).
Rollback does **not** downgrade the database — if the bad release ran
a migration, restore from backup (§5) or write a forward fix;
`alembic downgrade` against production data needs owner approval.

## 3. Option B — AWS EKS (Helm / ArgoCD)

Prerequisites are the Step 12 gates in `docs/DEPLOYMENT.md` (AWS
account + billing, domain/ACM, OIDC IdP, GitHub Environments with
production reviewers, key spend caps).

```bash
# 1. Infrastructure (VPC/EKS/ECR/RDS/ElastiCache/IAM/Secrets Manager)
cd deploy/terraform
cp backend.hcl.example backend.hcl        # fill real backend values
cp terraform.tfvars.example terraform.tfvars
terraform init -backend-config=backend.hcl
terraform plan    # review every resource + cost before apply
terraform apply

# 2. Bedrock guardrail (Standard tier for Japanese)
uv run python infra/bedrock/create_guardrail.py --region ap-northeast-1 --tier STANDARD
# record guardrail ID/version into Secrets Manager

# 3. Cluster policies
aws eks update-kubeconfig --name <cluster> --region ap-northeast-1
kubectl apply -f deploy/security/mtls-and-pss.yaml

# 4. Deploy (staging values first; CD does this when gated on)
helm upgrade --install alba-one deploy/helm/alba-one \
  --namespace alba-one --create-namespace \
  -f deploy/helm/alba-one/values.yaml \
  -f deploy/helm/alba-one/values-staging.yaml \
  --set api.image.tag=sha-<commit> \
  --set worker.image.tag=sha-<commit> \
  --set web.image.tag=sha-<commit> \
  --atomic --timeout 10m
kubectl -n alba-one rollout status deploy/alba-one-api
curl -fsS https://<staging-host>/api/v1/health/deep
```

Migrations run via the chart's migration job; confirm it completed
(`kubectl -n alba-one get jobs`) before judging api health. Production
is the same command with `values-prod.yaml`, a `v*.*.*` tag image, and
the `production` Environment approval in CD (or manual ArgoCD sync of
`deploy/gitops/applications.yaml`). Ingress host/TLS secret in values
are placeholders (`alba-one.example.invalid`) until Step 12 supplies
the real domain.

### Rollback (Helm)

```bash
helm -n alba-one history alba-one
helm -n alba-one rollback alba-one <previous-revision> --timeout 10m
# or redeploy the previous image tag (CD rollback dispatch does this):
helm -n alba-one upgrade alba-one deploy/helm/alba-one \
  -f deploy/helm/alba-one/values.yaml -f deploy/helm/alba-one/values-prod.yaml \
  --set api.image.tag=<previous-tag> --set worker.image.tag=<previous-tag> \
  --set web.image.tag=<previous-tag> --atomic --timeout 10m
```

`--atomic` already auto-rolls-back a failed upgrade; manual rollback
is for a release that deployed cleanly but behaves badly. Same
database caveat as §2.4.

## 4. Image verification (GHCR)

CD signs every image with cosign keyless (workflow OIDC identity) and
attaches SBOM/provenance attestations. Verify before trusting a tag:

```bash
cosign verify ghcr.io/rajendra-pd-joshi/alba-one-api:sha-<commit> \
  --certificate-identity-regexp 'github.com/Rajendra-Pd-Joshi/ALBA-ONE' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## 5. Backup and restore

- **Compose host:** scheduled `pg_dump` of the `alba_one` database
  (custom format) + copy of `.env`/`infra/.env.prod` into the secret
  manager (not the backup bucket in plaintext), retained off-host.
  Restore: stop api/worker, `pg_restore` into a fresh database, run
  `alembic upgrade head`, start, smoke test. Test the restore before
  you need it — an untested backup is a hope.
- **EKS/RDS:** automated RDS snapshots + PITR (confirm retention in
  Terraform outputs at Step 12); restore = new instance from snapshot,
  repoint `DATABASE_URL` secret, migrate, smoke. Redis is cache/rate
  limit state — rebuild empty rather than restore.
- **What is not backed up by either:** provider-side state (Pinecone
  index if used — re-ingest from KB source), LangSmith traces, GHCR
  images (rebuildable from git + CD).

## 6. Key rotation

Follow [`deploy/runbooks/key-rotation.md`](../deploy/runbooks/key-rotation.md):
dual-secret window for `INTERNAL_S2S_*`, JWKS kid rollover for OIDC,
create-new → update secret store → rolling restart → revoke-old for
provider keys, emergency leak revocation order. On the compose host
the same sequence applies with `.env` edit + `docker compose up -d`
instead of ExternalSecret/Reloader. Rotating `SESSION_SECRET` logs
everyone out — schedule it.

## 7. Base image digest refresh

All Dockerfiles pin base images by `@sha256:` digest. Monthly or on a
CVE advisory:

```bash
docker buildx imagetools inspect ghcr.io/astral-sh/uv:0.4.20-python3.12-bookworm-slim
docker buildx imagetools inspect python:3.12.7-slim-bookworm
docker buildx imagetools inspect node:22.11.0-bookworm-slim
```

Copy the multi-arch manifest `Digest:` into the `ARG` headers of
`apps/api/Dockerfile`, `apps/api/Dockerfile.mcp`, `apps/web/Dockerfile`
(and digest-pinned images in `infra/docker-compose.prod-like.yml`),
run `bash ci/scripts/check_images.sh`, open a PR — CI rebuilds all 25
images and Trivy-gates them.

## 8. Local TLS and read-only rootfs (prod-like compose)

No TLS keys live in this repo. Locally, the Caddy `proxy` service uses
`tls internal` (`deploy/docker/Caddyfile`) with an ephemeral CA in
tmpfs. To trust it on your workstation:

```bash
docker compose -f infra/docker-compose.prod-like.yml up -d proxy
docker compose -f infra/docker-compose.prod-like.yml cp proxy:/data/caddy/pki/authorities/local/root.crt /tmp/alba-local-ca.crt
# macOS:  sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain /tmp/alba-local-ca.crt
# Ubuntu: sudo cp /tmp/alba-local-ca.crt /usr/local/share/ca-certificates/alba-local-ca.crt && sudo update-ca-certificates
```

Real staging/production TLS is Caddy/Let's Encrypt (compose host),
ALB + ACM or cert-manager (EKS), or provider-managed (PaaS) — decided
at Step 12 with the domain.

Every service runs `read_only: true` / `readOnlyRootFilesystem: true`,
`cap_drop: [ALL]`, `no-new-privileges:true`, user `10001:10001`.
Writable paths are tmpfs/emptyDir only: `/tmp` everywhere, plus
`/app/.next/cache` for web. Bytecode is compiled at image build
(`UV_COMPILE_BYTECODE=1`, `PYTHONDONTWRITEBYTECODE=1` at runtime). If
a container crashes writing somewhere else, that is a bug to fix in
the image — not a reason to drop read-only.

## 9. Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| API exits listing many violations | Live contract incomplete (§1) | Fix every listed item; do not bypass startup checks |
| `APP_ENV is unset; treating as production-strict` | `.env` not loaded / wrong env file | Set `APP_ENV` explicitly; check compose `env_file` / `ALBA_PROD_ENV_FILE` |
| Web redirects loop / login fails | `WEB_BASE_URL` ≠ public URL, OIDC redirect URI mismatch | Align both with the real domain; check `OIDC_ISSUER` discovery |
| Web refuses to start, mocks error | `NEXT_PUBLIC_USE_MOCKS=true` in staging/production | Set `false` and rebuild (it is inlined at build time) |
| MCP tools time out / abstain | MCP profile not running, wrong `MCP_TRANSPORT_MODE` | Start the profile; deployed = `streamable_http`, ports 8101–8122 |
| Decisions vanish on restart | SQLite/`DATABASE_AUTO_CREATE` in a deployed env | Point `DATABASE_URL` at Postgres, run Alembic |
| `pgvector` extension errors on migrate | Plain `postgres:16` image / extension not created | Use pgvector-enabled Postgres; check migration 0004 |
| CD deploy job skipped | Gates off by design | Set `vars.DEPLOY_ENABLED=true` + `vars.DEPLOY_METHOD` (Step 12) |
| CD image push fails on permissions | GHCR package settings | Repo Settings → Actions → workflow permissions / package access |
| Helm upgrade times out, auto-rolls-back | Image pull, secret, or probe failure | `kubectl -n alba-one describe pod`, check ExternalSecret sync + image tag exists in GHCR |
| Trivy gate fails in CI | New CRITICAL/HIGH CVE in base image | Refresh base digests (§7); do not lower the gate silently |

## 10. Unverified until Step 12

Workflows never run on GitHub; images never pushed/pulled; Helm never
applied to a cluster; Terraform never planned/applied; Bedrock,
gateway, Pinecone, Cohere, live Postgres/Redis TLS never exercised
with real credentials; backup/restore never rehearsed. First execution
of each step above is a verification, with the smoke tests in §1 as
the pass criteria.
