# ALBA ONE — Terraform (AWS EKS path)

Step 11 packaging only. **Nothing has been applied; there is no cloud spend.**
The target choice (this EKS path vs a simpler demo host) is the Step 12 user
gate — see `deploy/helm/README.md` for the demo-host alternative, which needs
none of this directory.

## What it provisions

VPC (public/private/data subnets, NAT toggle) · EKS cluster + managed node
group + core addons · ECR repos (api/web/worker + 22 MCP) · RDS PostgreSQL 16
(Multi-AZ in production, KMS, `rds.force_ssl=1`, IAM auth; pgvector extension
is created by Alembic/app SQL, not Terraform) · ElastiCache Redis 7 (TLS,
at-rest KMS) · KMS CMK with rotation · Secrets Manager containers
(`alba-one/<env>/app|providers|s2s`, values owner-populated) · IRSA roles
(api Bedrock, external-secrets read, worker/mcp least-privilege empty) ·
security groups (data stores VPC-only).

## Cost warning

TODO(owner): price before apply. Rough always-on drivers in ap-northeast-1:
EKS control plane, NAT gateway(s), node instances, RDS (Multi-AZ doubles it),
ElastiCache, ECR/KMS/Secrets (small). A staging stack with
`single_nat_gateway=true`, 2× t3.large, db.t4g.medium and cache.t4g.small is
typically a few hundred USD/month; production Multi-AZ + per-AZ NAT is
materially more. **Do not apply until the Step 12 target + budget decision.**
Use `terraform plan` and a pricing calculator; set AWS Budgets alerts first.

## Apply order (Step 12, after target decision)

1. Create state bucket + DynamoDB lock table out of band; copy
   `backend.hcl.example` → `backend.hcl` (uncommitted) with real names.
2. `cp terraform.tfvars.example terraform.tfvars`; fill TODO(owner) values;
   export `TF_VAR_redis_auth_token` from a secret store.
3. `terraform init -backend-config=backend.hcl`
4. `terraform plan` → review → `terraform apply` (owner-approved spend).
5. Populate Secrets Manager values (app/providers/s2s) out of band; build
   `DATABASE_URL` from `rds_endpoint` + master secret, `REDIS_URL` from
   `redis_primary_endpoint`.
6. `aws eks update-kubeconfig --name $(terraform output -raw eks_cluster_name)`;
   install ingress-nginx, External Secrets Operator (+ ClusterSecretStore
   using `irsa_role_arns.external-secrets`), cert-manager as chosen.
7. Push images to ECR; set Helm `global.imageRegistry` to
   `ecr_registry_url`, IRSA annotations from `irsa_role_arns`, then deploy via
   ArgoCD (`deploy/gitops/applications.yaml`) or `helm upgrade --install`.

## Validation status

`terraform validate` / `plan` were **not run** for Step 11 (no terraform
binary in the packaging environment, no AWS account). HCL was checked by
brace/paren balance + placeholder inventory only. First Step 12 action on a
machine with Terraform: `terraform init -backend=false && terraform validate`
then a reviewed `plan` — expect small fixes (addon versions, engine patch
versions) before any apply.
