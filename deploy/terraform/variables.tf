# All inputs for the EKS path. The demo-host path needs none of this (see
# deploy/helm/README.md). Example values: terraform.tfvars.example.

variable "environment" {
  description = "Environment name: staging or production (drives Multi-AZ, deletion protection, secret names)."
  type        = string
  default     = "staging"
  validation {
    condition     = contains(["staging", "production"], var.environment)
    error_message = "environment must be staging or production."
  }
}

variable "aws_region" {
  description = "AWS region. Tokyo (ap-northeast-1) matches the architecture assumption."
  type        = string
  default     = "ap-northeast-1"
}

variable "project" {
  description = "Name prefix for every resource."
  type        = string
  default     = "alba-one"
}

variable "vpc_cidr" {
  description = "VPC CIDR. Must match Helm networkPolicy.vpcCidr."
  type        = string
  default     = "10.20.0.0/16"
}

variable "az_count" {
  description = "Availability zones to spread subnets/nodes across (2 or 3)."
  type        = number
  default     = 2
  validation {
    condition     = contains([2, 3], var.az_count)
    error_message = "az_count must be 2 or 3."
  }
}

variable "single_nat_gateway" {
  description = "true = one NAT gateway (cheaper, AZ single point of failure; staging/demo). false = one per AZ (production)."
  type        = bool
  default     = true
}

variable "kubernetes_version" {
  description = "EKS Kubernetes version. TODO(owner): confirm supported version at apply time."
  type        = string
  default     = "1.31"
}

variable "cluster_endpoint_public_access" {
  description = "Allow public EKS API endpoint (restrict with cluster_endpoint_public_access_cidrs). TODO(owner): prefer private + bastion/VPN for production."
  type        = bool
  default     = true
}

variable "cluster_endpoint_public_access_cidrs" {
  description = "CIDRs allowed to reach the public EKS API endpoint. TODO(owner): set to office/VPN egress, never 0.0.0.0/0 in production."
  type        = list(string)
  default     = ["203.0.113.0/32"] # example.invalid documentation range; replace
}

variable "node_instance_types" {
  description = "EKS managed node group instance types. TODO(owner): size from measured load (25 pods at replicaCount 1+)."
  type        = list(string)
  default     = ["t3.large"]
}

variable "node_desired_size" {
  description = "Desired node count."
  type        = number
  default     = 2
}

variable "node_min_size" {
  description = "Minimum node count."
  type        = number
  default     = 2
}

variable "node_max_size" {
  description = "Maximum node count (cluster autoscaler ceiling)."
  type        = number
  default     = 4
}

variable "mcp_server_names" {
  description = "MCP server names from registry.yaml; one ECR repo alba-one-mcp-<name with dashes> each. Keep in sync with the registry (22)."
  type        = list(string)
  default = [
    "knowledge_base", "sql_readonly", "departments", "approvals",
    "experiment_tracking", "benchmark_registry", "decision_history", "memory",
    "delivery_planning", "staffing", "vessel_allocation", "document_extraction",
    "deployment_status", "web_search", "news_search", "competitor_intel",
    "model_benchmarks", "papers", "github_releases", "market_data",
    "weather_marine", "regulatory_jp",
  ]
}

variable "db_instance_class" {
  description = "RDS PostgreSQL instance class. TODO(owner): tune from measured load."
  type        = string
  default     = "db.t4g.medium"
}

variable "db_allocated_storage_gb" {
  description = "RDS allocated storage (GiB), gp3."
  type        = number
  default     = 50
}

variable "db_max_allocated_storage_gb" {
  description = "RDS storage autoscaling ceiling (GiB)."
  type        = number
  default     = 200
}

variable "db_engine_version" {
  description = "RDS PostgreSQL version (pgvector extension is enabled by migration/app SQL, not Terraform)."
  type        = string
  default     = "16.4"
}

variable "redis_node_type" {
  description = "ElastiCache Redis node type. TODO(owner): tune from measured load."
  type        = string
  default     = "cache.t4g.small"
}

variable "redis_auth_token" {
  description = "ElastiCache AUTH token (sensitive). TODO(owner): supply via TF_VAR_redis_auth_token from a secret store, never commit. Null disables AUTH (staging only; transit encryption stays on)."
  type        = string
  default     = null
  sensitive   = true
}

variable "secrets_recovery_window_days" {
  description = "Secrets Manager deletion recovery window (0 = immediate, staging; 30 recommended production)."
  type        = number
  default     = 7
}

variable "k8s_namespace" {
  description = "Kubernetes namespace the Helm release runs in; IRSA trust policies are scoped to it. Must match the ArgoCD destination namespace."
  type        = string
  default     = "alba-one-staging" # TODO(owner): alba-one-prod for production
}

variable "tags" {
  description = "Extra tags merged onto every resource."
  type        = map(string)
  default     = {}
}
