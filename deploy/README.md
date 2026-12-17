# ALBA ONE — Deployment Artifacts (`deploy/README.md`)

Repo: `Rajendra-Pd-Joshi/ALBA-ONE`. Step 11 packaging: everything here
is **packaged, not deployed**. The target choice (single-host Compose
demo vs AWS EKS vs PaaS), GitHub push, domain/TLS, provider keys, and
spend are Step 12 owner gates — see
[`docs/DEPLOYMENT.md`](../docs/DEPLOYMENT.md) for the options
comparison and gates checklist, and
[`docs/RUNBOOK_DEPLOY.md`](../docs/RUNBOOK_DEPLOY.md) for procedures.

## 1. Repository separation: `infra/` vs `deploy/`

- **`infra/` (local development, demo host, bootstrap)**:
  - `infra/docker-compose.yml`: developer/demo Compose with MCP
    profiles (`core` 5, `domain` 8, `external` 9, `all` 22 servers,
    ports 8101–8122) plus api, Postgres, Redis. Reads `../.env`.
  - `infra/docker-compose.prod-like.yml`: hardened single-host stack
    (Caddy edge, web, api, worker, MCP, Postgres+pgvector, Redis,
    egress proxy; `read_only: true`, `cap_drop: [ALL]`,
    `no-new-privileges:true`, `edge`/`app`/`data`/`egress` networks).
    This is the Option A demo-host target; it is **not** by itself a
    production deployment — `APP_ENV=staging/production` still requires
    the full live-mode contract enforced by `core/startup_checks.py`.
  - `infra/seed/`: synthetic demo data (`01_synthetic_demo_company.sql`,
    `02_kb_readonly_views.sql`, `synthetic_demo_data.json`). Synthetic
    only; real tenant data is a Step 12 decision.
  - `infra/bedrock/create_guardrail.py`: AWS Bedrock Standard-tier
    guardrail provisioning script (needs AWS credentials; not run).
- **`deploy/` (staging/production artifacts)**:
  - `deploy/docker/Caddyfile`: edge TLS reverse proxy + security
    headers (HSTS, CSP, `X-Frame-Options`, `X-Content-Type-Options`).
  - `deploy/terraform/`: VPC, EKS cluster + node group, ECR, IAM/IRSA,
    RDS PostgreSQL 16 (`pgvector`, KMS, forced SSL), ElastiCache
    Redis 7 (transit encryption), Secrets Manager. State backend and
    tfvars come from `backend.hcl.example` /
    `terraform.tfvars.example` at Step 12 — nothing applied yet.
  - `deploy/helm/alba-one/`: Helm chart (base `values.yaml` +
    `values-prod.yaml` / `values-staging.yaml` / `values-dev.yaml`
    labelled not-for-production; migration job, ExternalSecret,
    HPA/PDB, ingress, MCP deployments). Image naming is
    `<global.imageRegistry>/<repository>:<tag>` and already defaults
    to `ghcr.io/rajendra-pd-joshi` + `alba-one-api` / `-worker` /
    `-web` / `-mcp-<server>`; CD sets the tag to `sha-<commit>` (or
    the rollback tag). Ingress host is still the
    `alba-one.example.invalid` placeholder (`TODO(owner)`).
  - `deploy/gitops/applications.yaml`: ArgoCD `Application` manifests
    for `Rajendra-Pd-Joshi/ALBA-ONE` (automated sync to staging;
    manual approval for production). ArgoCD itself is not installed
    by anything in this repo yet.
  - `deploy/security/mtls-and-pss.yaml`: Pod Security `restricted` +
    Istio `STRICT` mTLS policies.
  - `deploy/observability/`: Prometheus alert rules (runbook URLs
    point at this repo) and Argo Rollouts analysis.
  - `deploy/runbooks/key-rotation.md`: secret inventory, dual-secret
    S2S rotation, emergency leak revocation.

## 2. CI/CD shape (`.github/workflows/`)

- `ci.yml` (push/PR to `main`, no secrets, dummy fake-mode env):
  gitleaks, backend ruff/mypy/pytest, web typecheck/vitest/build,
  offline eval critical gate, build+hardening+Trivy for all 25 images
  (api/worker/web + 22 MCP), compose config validation, Helm
  lint/template for base+prod+staging+dev values, Terraform
  fmt/validate (`-backend=false`, no credentials).
- `cd.yml` (push to `main` / tag `v*.*.*`): build + push 25 images to
  GHCR (`ghcr.io/rajendra-pd-joshi/alba-one-*`, sha + semver tags),
  cosign keyless signing, SBOM/provenance attestations. Optional ECR
  mirror (`vars.ECR_ENABLED=true`). **Deploys are gated**:
  `vars.DEPLOY_ENABLED=true` + `vars.DEPLOY_METHOD=helm|compose-ssh`;
  staging from `main`, production from tags behind the `production`
  GitHub Environment (required reviewers = manual approval, configure
  at Step 12), rollback via manual workflow dispatch with
  `rollback_image_tag`. Merging without those vars deploys nothing and
  spends nothing; `vars.CD_ENABLED=false` disables even image pushes.
- Both workflows are local-only until the Step 12 push gate. They have
  never run on GitHub; first run is a verification step.

## 3. Order of operations — Option A (single-host Compose demo)

Full procedure in [`docs/RUNBOOK_DEPLOY.md`](../docs/RUNBOOK_DEPLOY.md)
§2. Summary: provision host + domain → install Docker → clone repo →
create `.env`/`infra/.env.prod` on the host via secure entry (fake-demo
defaults or live contract) → `docker compose -f
infra/docker-compose.prod-like.yml up -d --build` (or profiled dev
compose) → Alembic migrate + optional synthetic seed → smoke
`/api/v1/health` + web login → backups scheduled. Updates via CD
`compose-ssh` once enabled, or manual `git checkout <sha>` + compose
up on the host.

## 4. Order of operations — Option B (AWS EKS production)

Full procedure in [`docs/RUNBOOK_DEPLOY.md`](../docs/RUNBOOK_DEPLOY.md)
§3. Summary:

1. AWS account, domain/ACM, OIDC IdP, GitHub Environments/reviewers,
   and spend caps approved (Step 12 gates).
2. Terraform backend + tfvars from the `.example` files, then
   `terraform init -backend-config=... && terraform plan && terraform
   apply` in `deploy/terraform/` (VPC/EKS/ECR/RDS/ElastiCache/IAM).
3. Bedrock guardrail: `uv run python infra/bedrock/create_guardrail.py
   --region ap-northeast-1 --tier STANDARD`; record ID/version into
   Secrets Manager.
4. App secrets in AWS Secrets Manager → ExternalSecret → cluster.
   Never commit `.env` or TLS keys.
5. Namespace PodSecurity + mTLS: `kubectl apply -f
   deploy/security/mtls-and-pss.yaml`.
6. Migrations via the chart's migration job (Alembic `upgrade head`
   against RDS); seed only if synthetic data was approved.
7. Deploy via CD `helm` path or ArgoCD
   (`kubectl apply -f deploy/gitops/applications.yaml`); verify
   staging `/api/v1/health/deep` and smoke tests before approving the
   production sync/tag deploy.

## 5. Unverified until Step 12

No workflow has run on GitHub; no image has been pushed to or pulled
from GHCR/ECR; no Helm release, Terraform plan/apply, Bedrock
guardrail, or live provider call has happened; migrations have not run
against a live Postgres. See `docs/DEPLOYMENT.md`
§"Unverified until Step 12".
