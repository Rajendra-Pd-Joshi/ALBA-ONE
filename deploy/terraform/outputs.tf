output "vpc_id" {
  description = "VPC id."
  value       = aws_vpc.main.id
}

output "vpc_cidr" {
  description = "VPC CIDR; set Helm networkPolicy.vpcCidr to this."
  value       = aws_vpc.main.cidr_block
}

output "private_subnet_ids" {
  description = "Private (node) subnet ids."
  value       = aws_subnet.private[*].id
}

output "data_subnet_ids" {
  description = "Private data subnet ids (RDS/Redis)."
  value       = aws_subnet.data[*].id
}

output "eks_cluster_name" {
  description = "EKS cluster name (aws eks update-kubeconfig --name <this>)."
  value       = aws_eks_cluster.main.name
}

output "eks_cluster_endpoint" {
  description = "EKS API endpoint."
  value       = aws_eks_cluster.main.endpoint
}

output "ecr_registry_url" {
  description = "ECR registry host; set Helm global.imageRegistry to this on the EKS path."
  value       = split("/", aws_ecr_repository.main["alba-one-api"].repository_url)[0]
}

output "ecr_repository_urls" {
  description = "Map of ECR repository name to URL (api/web/worker + 22 MCP)."
  value       = { for k, r in aws_ecr_repository.main : k => r.repository_url }
}

output "rds_endpoint" {
  description = "RDS PostgreSQL endpoint host:port (DATABASE_URL host; sslmode=require)."
  value       = aws_db_instance.postgres.endpoint
}

output "rds_master_secret_arn" {
  description = "Secrets Manager ARN of the AWS-managed RDS master password."
  value       = aws_db_instance.postgres.master_user_secret[0].secret_arn
}

output "redis_primary_endpoint" {
  description = "ElastiCache Redis primary endpoint (REDIS_URL host, TLS port 6379)."
  value       = aws_elasticache_replication_group.redis.primary_endpoint_address
}

output "secret_arns" {
  description = "Secrets Manager container ARNs by group (app/providers/s2s); owner populates values."
  value       = { for k, s in aws_secretsmanager_secret.app : k => s.arn }
}

output "kms_key_arn" {
  description = "CMK ARN used across EKS/RDS/Redis/ECR/Secrets."
  value       = aws_kms_key.main.arn
}

output "irsa_role_arns" {
  description = "IRSA role ARNs by component; wire into Helm serviceAccountAnnotations."
  value       = { for k, r in aws_iam_role.irsa : k => r.arn }
}
