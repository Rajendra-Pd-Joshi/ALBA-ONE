# Managed data stores + KMS + Secrets Manager containers.
# Secret VALUES are never in Terraform state by design here: the containers
# are created empty and the owner populates them out of band (Step 12), then
# External Secrets Operator syncs them into the cluster (Helm ExternalSecret).
# Exception: the RDS master password is AWS-managed (manage_master_user_password).

resource "aws_kms_key" "main" {
  description             = "ALBA ONE (${var.environment}) CMK: EKS secrets, RDS, ElastiCache, ECR, Secrets Manager"
  deletion_window_in_days = 30
  enable_key_rotation     = true
}

resource "aws_kms_alias" "main" {
  name          = "alias/${local.name}"
  target_key_id = aws_kms_key.main.key_id
}

resource "aws_db_parameter_group" "postgres16" {
  name   = "${local.name}-pg16-tls"
  family = "postgres16"
  parameter {
    name  = "rds.force_ssl"
    value = "1"
  }
  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_db_subnet_group" "main" {
  name       = "${local.name}-db-subnets"
  subnet_ids = aws_subnet.data[*].id
}

resource "aws_db_instance" "postgres" {
  identifier                            = "${local.name}-pg"
  engine                                = "postgres"
  engine_version                        = var.db_engine_version
  instance_class                        = var.db_instance_class
  allocated_storage                     = var.db_allocated_storage_gb
  max_allocated_storage                 = var.db_max_allocated_storage_gb
  storage_type                          = "gp3"
  storage_encrypted                     = true
  kms_key_id                            = aws_kms_key.main.arn
  multi_az                              = local.is_prod
  db_name                               = "alba_one"
  username                              = "alba_app"
  manage_master_user_password           = true
  master_user_secret_kms_key_id         = aws_kms_key.main.arn
  iam_database_authentication_enabled   = true
  db_subnet_group_name                  = aws_db_subnet_group.main.name
  parameter_group_name                  = aws_db_parameter_group.postgres16.name
  vpc_security_group_ids                = [aws_security_group.rds.id]
  publicly_accessible                   = false
  deletion_protection                   = local.is_prod
  backup_retention_period               = local.is_prod ? 14 : 3
  performance_insights_enabled          = true
  performance_insights_kms_key_id       = aws_kms_key.main.arn
  skip_final_snapshot                   = !local.is_prod
  final_snapshot_identifier             = local.is_prod ? "${local.name}-pg-final" : null
  # pgvector: CREATE EXTENSION vector runs via Alembic/app SQL after apply;
  # Terraform cannot create extensions inside the database.
}

resource "aws_elasticache_subnet_group" "main" {
  name       = "${local.name}-redis-subnets"
  subnet_ids = aws_subnet.data[*].id
}

resource "aws_elasticache_replication_group" "redis" {
  replication_group_id       = "${local.name}-redis"
  description                = "ALBA ONE (${var.environment}) Redis: TLS + at-rest encryption"
  engine                     = "redis"
  engine_version             = "7.1"
  node_type                  = var.redis_node_type
  num_cache_clusters         = local.is_prod ? 2 : 1
  port                       = 6379
  subnet_group_name          = aws_elasticache_subnet_group.main.name
  security_group_ids         = [aws_security_group.redis.id]
  at_rest_encryption_enabled = true
  kms_key_id                 = aws_kms_key.main.arn
  transit_encryption_enabled = true
  transit_encryption_mode    = "required"
  auth_token                 = var.redis_auth_token
  automatic_failover_enabled = local.is_prod
  multi_az_enabled           = local.is_prod
  snapshot_retention_limit   = local.is_prod ? 7 : 1
}

# Secret containers matching Helm ExternalSecret remote layout:
#   alba-one/<environment>/app | /providers | /s2s
resource "aws_secretsmanager_secret" "app" {
  for_each                = toset(["app", "providers", "s2s"])
  name                    = "${var.project}/${var.environment}/${each.value}"
  description             = "ALBA ONE ${var.environment} ${each.value} secrets (values owner-populated, Step 12)"
  kms_key_id              = aws_kms_key.main.arn
  recovery_window_in_days = var.secrets_recovery_window_days
}
