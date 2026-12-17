# ALBA ONE — Deployment Options & Step 12 Decision (`docs/DEPLOYMENT.md`)

Repo: `Rajendra-Pd-Joshi/ALBA-ONE`. Written at Step 11 (deployment
packaging, part C). **Nothing in this document is deployed.** Steps 2–11
are local commits, not pushed; no cloud account, domain, key, or spend
has been approved. This file exists so the Step 12 target choice is a
decision, not a discovery exercise.

Companion files: [`deploy/README.md`](../deploy/README.md) (artifact
map + order of operations), [`docs/RUNBOOK_DEPLOY.md`](RUNBOOK_DEPLOY.md)
(step-by-step procedures, rollback, backup/restore, troubleshooting),
[`.env.example`](../.env.example) (complete env contract),
[`.github/workflows/ci.yml`](../.github/workflows/ci.yml) and
[`.github/workflows/cd.yml`](../.github/workflows/cd.yml).

## What is being deployed

25 container images, all built from digest-pinned, non-root
(`10001:10001`), read-only-rootfs Dockerfiles:

| Image | Source | Count |
| --- | --- | --- |
| `alba-one-api` | `apps/api/Dockerfile` target `api` | 1 |
| `alba-one-worker` | `apps/api/Dockerfile` target `worker` | 1 |
| `alba-one-web` | `apps/web/Dockerfile` | 1 |
| `alba-one-mcp-<server>` | `apps/api/Dockerfile.mcp` (`MCP_SERVER`/`MCP_EXTRA` args) | 22 (ports 8101–8122; 5 core, 8 domain, 9 external) |

Plus PostgreSQL 16 + pgvector, Redis 7, an OIDC provider, and — only in
live mode — an LLM gateway key, embedding/rerank providers, and AWS
Bedrock Guardrails. CD publishes images to GHCR as
`ghcr.io/rajendra-pd-joshi/alba-one-*` (sha + semver tags, cosign
keyless signatures, SBOM/provenance attestations) once pushed; deploys
stay gated behind `vars.DEPLOY_ENABLED` (see `cd.yml` header).

### The fake/live line (applies to every option)

`core/startup_checks.py` refuses to boot with `APP_ENV=staging` or
`production` if any of these hold: `LLM_MODE`/`BEDROCK_MODE`/
`EMBEDDING_MODE`/`RERANK_MODE`/`MCP_EXTERNAL_MODE`/
`DEPLOYMENT_STATUS_MODE=fake`, `VECTOR_STORE_MODE=local`,
`MEMORY_MODE=in_memory`, `MCP_TRANSPORT_MODE=in_process_test`,
`AUTH_STUB_ENABLED=true`, placeholder secrets, non-TLS
`DATABASE_URL`/`REDIS_URL`, missing/non-HTTPS OIDC, or a missing
Bedrock guardrail. So there are exactly two honest demo postures:

1. **Labelled fake demo** — `APP_ENV=development`, fake modes,
   synthetic seed data, auth stub, zero provider spend. Proves the
   workflow/UI/guardrail shape; proves nothing about live model quality.
2. **Live staging/production** — every mode `live`, real OIDC, real
   keys with spend caps, TLS everywhere. This is the only posture that
   may be called staging/production, and it costs money per request.

There is no third "production but fake LLM" option; the code forbids it
on purpose.

## Option A — Single-host Docker Compose demo

One small VPS (or a home/office machine) running
`infra/docker-compose.prod-like.yml` (Caddy edge, web, api, worker,
core MCP servers, Postgres+pgvector, Redis, egress proxy) or the
profiled `infra/docker-compose.yml` (`--profile core|domain|external|all`).

- **Cost drivers (estimates, verify at Step 12):** VPS roughly
  USD 10–40/month for 4–8 GB RAM (all 22 MCP servers + Postgres on one
  host wants the upper end; core profile only fits the lower end);
  domain ~USD 10–15/year; TLS free via Caddy/Let's Encrypt. Fake mode:
  zero provider spend. Live mode: gateway/embedding/rerank/Bedrock
  usage on top, capped by `OPS_MAX_COST_USD_PER_TENANT_DAILY` and the
  provider-side cap set at key creation.
- **Pros:** cheapest credible demo; one machine to back up
  (`pg_dump` + volume snapshot); prod-like compose already encodes
  read-only rootfs, `cap_drop: [ALL]`, network segmentation; CD
  `compose-ssh` deploy path is already wired (gated).
- **Cons:** single point of failure, no HA/autoscaling; host patching
  and disk/backup discipline are manual; running all 22 MCP servers is
  wasteful — core profile (5) plus api/worker/web is the sane demo set;
  `APP_ENV=staging` on this host still requires the full live-mode
  contract above (TLS DB/Redis, OIDC) or it will not boot — for a fake
  demo keep `APP_ENV=development` and label it a demo.
- **Fit:** portfolio/demo link, first live-mode smoke with capped keys,
  synthetic data only.

## Option B — AWS EKS production

The path `deploy/` already describes: Terraform
(`deploy/terraform/` — VPC, EKS cluster + node group, ECR, IAM/IRSA,
RDS PostgreSQL 16 + pgvector, ElastiCache Redis 7, KMS, Secrets
Manager), Helm chart (`deploy/helm/alba-one`, base + prod/staging/dev
values, GHCR image naming already aligned), ArgoCD GitOps
(`deploy/gitops/applications.yaml`), Istio mTLS + Pod Security
`restricted` (`deploy/security/`), Prometheus alerts
(`deploy/observability/`), Bedrock Guardrails (Standard tier,
`ap-northeast-1`), Secrets Manager + ExternalSecret + Reloader
rotation (`deploy/runbooks/key-rotation.md`).

Architecture mapping: GHCR (or ECR mirror, `vars.ECR_ENABLED`) →
Helm `global.imageRegistry` + per-service `image.repository`
(`alba-one-api` etc.) → EKS deployments (api/worker/web HPA + PDB,
MCP servers per profile) → RDS/ElastiCache in private subnets →
ALB + ACM TLS → Route 53 domain. CD `helm` deploy path (OIDC role →
`aws eks update-kubeconfig` → `helm upgrade --atomic`) is wired and
gated; production additionally needs the `production` GitHub
Environment's required reviewers configured.

- **Cost drivers (estimates, verify at Step 12):** EKS control plane
  ~USD 73/month before nodes; nodes for ~25 workloads + system pods
  realistically USD 100–300/month; RDS Multi-AZ + ElastiCache
  USD 80–250/month; ALB, NAT, EBS, CloudWatch, data transfer on top.
  A realistic floor is **several hundred USD/month** before any LLM
  spend — roughly 10–20× Option A. Bedrock/gateway usage is separate.
- **Pros:** the only option that is honestly "production": HA,
  autoscaling, managed data tier, mTLS, GitOps, signed images,
  zero-downtime rotation, audit trail.
- **Cons:** needs an AWS account with billing, a Terraform state
  backend + tfvars (see `deploy/terraform/backend.hcl.example` /
  `terraform.tfvars.example`), IAM OIDC role for CD, an OIDC IdP, a
  domain, and ongoing platform operations. Terraform/Helm are
  packaged and CI-validated (`fmt`/`validate`, `helm lint/template`)
  but have never been planned/applied against an account or cluster;
  ingress host is still the `alba-one.example.invalid` placeholder
  (`TODO(owner)`) and ArgoCD itself is not installed by Terraform.
- **Fit:** a real tenant/customer deployment. Overkill for a demo.

## Option C — PaaS middle ground (Fly.io / Render / Railway class)

The images are plain OCI containers, so a PaaS can run them — but 25
services is the wrong shape for per-service PaaS pricing. The viable
subset is api + worker + web + 5 core MCP servers (8 services) plus
managed Postgres (must support pgvector) and Redis, with domain/external
MCP servers added only if a demo needs them.

- **Cost drivers (estimates, verify at Step 12):** roughly
  USD 30–100/month for 8 small services + managed Postgres/Redis,
  depending on always-on vs scale-to-zero (scale-to-zero breaks SSE/
  worker assumptions — keep api/worker always-on).
- **Pros:** managed TLS, deploys, and logs without operating a host or
  a cluster; faster than EKS to a public URL.
- **Cons:** per-service pricing punishes the 22-server design; private
  networking between 8+ services, pgvector availability, region choice
  (Tokyo latency), and egress controls vary by provider and must be
  checked; the Helm/ArgoCD investment does not transfer; CD would need
  a new gated deploy job for the chosen provider (not written — do not
  add until chosen).
- **Fit:** a public live demo if Option A's host operations are
  unwanted and Option B's cost is unjustified.

## Recommendation

1. **Now (Step 12a): Option A, labelled fake demo first** on a single
   host with the core profile, synthetic data, `APP_ENV=development`.
   It proves packaging end-to-end (build → GHCR → host → smoke) at
   near-zero spend and keeps every claim honest.
2. **Then, only with explicit spend approval: flip the same host to
   live mode** with capped keys (gateway + embedding + rerank +
   Bedrock), real OIDC, and `APP_ENV=staging` — accepting that
   startup checks will enforce the full contract. Measure real cost
   per decision before promising anyone a price.
3. **Option B only when there is a real tenant** (or an employer/
   customer requirement) that justifies several hundred USD/month and
   platform operations. Option C only if a public URL is needed and
   host operations are the blocker.

## Step 12 gates checklist (owner decisions, in order)

Nothing below is approved by Step 11. Each item needs an explicit
owner yes before the corresponding action:

- [ ] **Target choice:** A (compose demo) / B (EKS) / C (PaaS), and
      fake-demo vs live staging for the first deploy.
- [ ] **GitHub push:** push Steps 2–11 commits to
      `Rajendra-Pd-Joshi/ALBA-ONE` (activates CI; CD builds/pushes
      GHCR images on `main`/tags — set `vars.CD_ENABLED=false` first
      if even that is unwanted). Confirm GHCR package visibility
      (public vs private) for `alba-one-*`.
- [ ] **GitHub Environments:** create `staging` and `production`;
      add required reviewers to `production` (manual approval gate);
      set `vars.DEPLOY_ENABLED`, `vars.DEPLOY_METHOD`
      (`helm`|`compose-ssh`), health-check URL vars, and any
      `AWS_ROLE_ARN`/`EKS_CLUSTER`/`ECR_*` vars for the chosen path.
      Deploy secrets (`KUBE_CONFIG` or `DEPLOY_SSH_*`) via GitHub
      secret settings only.
- [ ] **Domain & TLS:** register/choose domain, DNS, and TLS route
      (Caddy/Let's Encrypt on compose; ACM + ALB or cert-manager on
      EKS; provider-managed on PaaS). Replace placeholder hosts
      (`alba-one.example.invalid` ingress host, OIDC issuer, CORS origins) with
      the real ones — they are placeholders, not owned endpoints.
- [ ] **Provider keys via secure entry + spend caps:** LLM gateway,
      OpenAI (if used directly), Pinecone (if `VECTOR_STORE_MODE=
      pinecone`), Cohere (if `RERANK_PROVIDER=cohere_direct`),
      LangSmith/Mem0/external MCP providers as enabled, AWS credentials
      for Bedrock. Each key created with a hard spend cap; values go
      to the secret manager / host `.env` / GitHub secrets through
      secure entry — never chat, never git. Set
      `OPS_MAX_COST_USD_PER_TENANT_DAILY` to match the approved cap.
- [ ] **OIDC provider:** real issuer/audience/JWKS + web client
      (`WEB_OIDC_CLIENT_ID/SECRET`, redirect URIs for the chosen
      domain); `AUTH_STUB_ENABLED=false`, `WEB_AUTH_MODE` unset.
- [ ] **Data decision:** synthetic seed only
      (`SEED_DEMO_DATA_ON_STARTUP`, `infra/seed/`) vs real tenant data.
      Real data additionally needs tenant onboarding, KB ingestion
      source, backup/restore test, and data-residency sign-off.
- [ ] **Migrations & seed plan:** Alembic `upgrade head` against the
      target Postgres (pgvector extension), seed on/off, and who runs
      it (see runbook). No migration has run against a live Postgres
      yet — first run is a Step 12 verification, not a formality.
- [ ] **Sign-offs:** eval thresholds (`evals/thresholds.yaml` is still
      `TODO(owner)`; proposed thresholds are not approved), golden-set
      review status, guardrail monitor-vs-enforce, and the exact
      public claim wording for whatever gets deployed (fake demo must
      be labelled fake; live staging must not be called production).
- [ ] **Rollback owner:** who can run the CD rollback dispatch /
      `helm rollback`, and the previous known-good image tag recorded
      before each production deploy.

## Unverified until Step 12

- CI/CD workflows have never run on GitHub (local YAML validation
  only); image matrix, Trivy gates, cosign signing, and GHCR pushes
  are unproven until the first push.
- No image has been pulled from GHCR/ECR by compose, Helm, or a PaaS;
  Helm chart rendering is validated in CI (`helm lint/template`) but
  no cluster has applied it; Terraform is `fmt`/`validate` only — no
  `plan`/`apply` against an AWS account.
- Live Postgres/pgvector, Redis TLS, Bedrock, gateway, Pinecone, and
  Cohere paths remain unverified with real credentials; all Step 2–10
  proof is local, labelled fake/local modes.
- Cost figures above are planning estimates, not quotes; re-price the
  chosen option at Step 12 before committing.
