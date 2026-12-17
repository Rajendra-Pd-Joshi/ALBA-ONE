# ALBA ONE — Terraform versions + partial backend (deploy/terraform/versions.tf)
# Step 11 packaging only: nothing has been applied and no cloud spend exists.
# The S3 backend is intentionally PARTIAL (no real bucket in git). Supply the
# rest at init time from an uncommitted file, e.g.:
#   cp backend.hcl.example backend.hcl   # TODO(owner): fill real bucket/table
#   terraform init -backend-config=backend.hcl
# For local validation only: terraform init -backend=false && terraform validate
terraform {
  required_version = ">= 1.8.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.70"
    }
    tls = {
      source  = "hashicorp/tls"
      version = "~> 4.0"
    }
  }
  backend "s3" {}
}

provider "aws" {
  region = var.aws_region
  default_tags {
    tags = local.common_tags
  }
}
