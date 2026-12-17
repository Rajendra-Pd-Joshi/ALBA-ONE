# ECR repositories: api/web/worker + one per MCP server (22). Image names must
# match Helm values repositories (alba-one-api, alba-one-mcp-<extra suffix>).
locals {
  ecr_repositories = toset(concat(
    ["alba-one-api", "alba-one-web", "alba-one-worker"],
    [for n in var.mcp_server_names : "alba-one-mcp-${replace(n, "_", "-")}"],
  ))
}

resource "aws_ecr_repository" "main" {
  for_each             = local.ecr_repositories
  name                 = each.value
  image_tag_mutability = "IMMUTABLE"
  force_delete         = !local.is_prod

  image_scanning_configuration {
    scan_on_push = true
  }
  encryption_configuration {
    encryption_type = "KMS"
    kms_key         = aws_kms_key.main.arn
  }
}

resource "aws_ecr_lifecycle_policy" "main" {
  for_each   = local.ecr_repositories
  repository = aws_ecr_repository.main[each.value].name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep last 20 tagged images"
      selection = {
        tagStatus     = "tagged"
        tagPrefixList = ["1.", "sha-"]
        countType     = "imageCountMoreThan"
        countNumber   = 20
      }
      action = { type = "expire" }
    }]
  })
}
