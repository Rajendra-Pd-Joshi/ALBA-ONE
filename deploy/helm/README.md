# ALBA ONE — Helm chart + deployment paths (Step 11 packaging)

Nothing is deployed. The target choice is the **Step 12 user gate**; both
paths below are packaged so the decision costs no rework. No cloud spend,
no push, and no real secret exists in this tree — every `TODO(owner)` /
`example.invalid` / `CHANGE_ME` value is owner-filled at deploy time.

## Chart contents

`alba-one/` renders: api/web/worker Deployments+Services (worker has no
Service), **22 MCP Deployments+Services** generated from
`apps/api/src/alba_one/mcp_servers/registry.yaml`, ConfigMap (non-secret env),
Secret (only `secrets.createSecret=true`, demo/dev) or ExternalSecret
(EKS path), Alembic migration hook Job (pre-install/pre-upgrade), HPA/PDB,
Ingress, default-deny NetworkPolicies, 4 ServiceAccounts. Pods run non-root
(10001), read-only rootfs, all caps dropped, RuntimeDefault seccomp.
MCP container port is 8100; Service port = registry port (8101–8122), and the
api gets `MCP_<NAME>_HOST`/`MCP_<NAME>_PORT` env pointing at each Service.
Images default to `ghcr.io/rajendra-pd-joshi/alba-one-{api,web,worker}` and
`alba-one-mcp-<extra>`; set `global.imageRegistry` to the ECR registry on the
EKS path. `global.imagePullSecrets` is optional.

### MCP drift check (CI)

`mcp.servers` in `values.yaml` is generated — never hand-edit the marked
block:

```sh
python3 ci/scripts/generate_helm_mcp.py          # regenerate after registry change
python3 ci/scripts/generate_helm_mcp.py --check  # CI gate: exit 1 on drift
```

## Path A — AWS EKS (architecture assumption)

Terraform (`deploy/terraform/`, see its README for cost warning + apply
order) → ECR images → External Secrets Operator → ArgoCD
(`deploy/gitops/applications.yaml`, staging auto-sync, prod manual) with
`values-staging.yaml` / `values-prod.yaml`. Fill: image registry (ECR),
IRSA annotations, OIDC/Bedrock config, ingress host/TLS, secret values in
AWS Secrets Manager, `networkPolicy.vpcCidr`.

## Path B — simpler demo host (single VM / PaaS / kind)

No Terraform, no ArgoCD, no External Secrets. Either the compose stack
(Step 11 part A) on one VM, or this chart on kind/k3s with the dev overlay:

```sh
helm upgrade --install alba-one deploy/helm/alba-one \
  -n alba-one-staging --create-namespace \
  -f deploy/helm/alba-one/values.yaml \
  -f deploy/helm/alba-one/values-dev.yaml
# dev overlay: in-cluster Postgres/Redis (ephemeral, NOT prod),
# chart-created placeholder Secret, fake LLM/MCP modes, no ingress.
```

Demo mode must stay labelled degraded/demo (fake LLM, synthetic data) and
must never be presented as production.

## Validation status (honest)

`helm lint` / `helm template` were **not run** — no helm binary in the
packaging environment. What was run: YAML parse of all values files, the
generator `--check` (22/22 registry match), a render-simulation script
checking every `.Values.*` reference in templates exists in merged values,
tab scan, and placeholder inventory. First Step 12 action with Helm
installed: `helm lint` + `helm template` for dev/staging/prod overlays and
fix anything that surfaces before installing.
