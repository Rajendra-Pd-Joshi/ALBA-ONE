# Security groups: cluster, nodes (via EKS-managed SG plus these data rules),
# RDS and Redis reachable only from inside the VPC (nodes live in private
# subnets; NetworkPolicy narrows further to api/worker/internal-MCP pods).
resource "aws_security_group" "cluster" {
  name        = "${local.name}-eks-cluster"
  description = "EKS control plane"
  vpc_id      = aws_vpc.main.id
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "rds" {
  name        = "${local.name}-rds"
  description = "RDS PostgreSQL from VPC only"
  vpc_id      = aws_vpc.main.id
  ingress {
    description = "PostgreSQL from EKS nodes (private subnets)"
    from_port   = 5432
    to_port     = 5432
    protocol    = "tcp"
    cidr_blocks = [var.vpc_cidr]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = [var.vpc_cidr]
  }
}

resource "aws_security_group" "redis" {
  name        = "${local.name}-redis"
  description = "ElastiCache Redis from VPC only"
  vpc_id      = aws_vpc.main.id
  ingress {
    description = "Redis TLS from EKS nodes (private subnets)"
    from_port   = 6379
    to_port     = 6379
    protocol    = "tcp"
    cidr_blocks = [var.vpc_cidr]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = [var.vpc_cidr]
  }
}
