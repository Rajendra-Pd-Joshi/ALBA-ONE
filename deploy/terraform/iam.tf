# IRSA roles (IAM Roles for Service Accounts), scoped to var.k8s_namespace.
# Wire the ARNs into Helm via <component>.serviceAccountAnnotations:
#   eks.amazonaws.com/role-arn: <arn from output irsa_role_arns>
# external-secrets runs in its own namespace (TODO(owner): confirm operator
# namespace/serviceaccount at install; default below is the chart default).

locals {
  oidc_issuer_host = replace(aws_iam_openid_connect_provider.eks.url, "https://", "")
  irsa_subjects = {
    api              = "system:serviceaccount:${var.k8s_namespace}:alba-one-api"
    worker           = "system:serviceaccount:${var.k8s_namespace}:alba-one-worker"
    mcp              = "system:serviceaccount:${var.k8s_namespace}:alba-one-mcp"
    external-secrets = "system:serviceaccount:external-secrets:external-secrets"
  }
}

resource "aws_iam_role" "irsa" {
  for_each = local.irsa_subjects
  name     = "${local.name}-irsa-${each.key}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.eks.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "${local.oidc_issuer_host}:sub" = each.value
          "${local.oidc_issuer_host}:aud" = "sts.amazonaws.com"
        }
      }
    }]
  })
}

# api: Bedrock guardrails/models + read its own secrets (ESO normally does
# this; api role kept minimal). TODO(owner): scope Bedrock resource ARNs to
# the chosen guardrail/model once known (Step 12 keys gate).
resource "aws_iam_role_policy" "api_bedrock" {
  name = "${local.name}-api-bedrock"
  role = aws_iam_role.irsa["api"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "BedrockGuardrailAndInvoke"
      Effect   = "Allow"
      Action   = ["bedrock:ApplyGuardrail", "bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
      Resource = "*" # TODO(owner): narrow to guardrail + model ARNs
    }]
  })
}

# external-secrets: read only this environment's secret containers + KMS decrypt.
resource "aws_iam_role_policy" "external_secrets" {
  name = "${local.name}-external-secrets-read"
  role = aws_iam_role.irsa["external-secrets"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadAlbaSecrets"
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
        Resource = [for s in aws_secretsmanager_secret.app : s.arn]
      },
      {
        Sid      = "DecryptWithCmk"
        Effect   = "Allow"
        Action   = ["kms:Decrypt"]
        Resource = [aws_kms_key.main.arn]
      },
    ]
  })
}

# worker/mcp: no AWS permissions by default (least privilege). Add policies
# here only when a concrete need is proven (TODO(owner)).
