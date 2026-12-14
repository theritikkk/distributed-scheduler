variable "aws_region" {
  description = "AWS region for the HA lab"
  type        = string
  default     = "ap-south-1"
}

variable "name" {
  description = "Resource name prefix"
  type        = string
  default     = "scheduler-ha-lab"
}

variable "instance_type" {
  description = "EC2 instance type for each HA node"
  type        = string
  default     = "m7i-flex.large"
}

variable "root_volume_gb" {
  description = "Encrypted gp3 root volume size per node"
  type        = number
  default     = 30
}

variable "allowed_cidr" {
  description = "CIDR allowed to reach the API, HAProxy stats, and monitoring ports"
  type        = string
  # No default: pass your own /32, e.g. -var="allowed_cidr=$(curl -s https://checkip.amazonaws.com)/32".
}

variable "exposed_ports" {
  description = "Operator-facing ports exposed only on node1 (monitoring/management)"
  type        = list(number)
  default     = [3001, 9091, 9093, 15672]
}

variable "backup_retention_days" {
  description = "S3 lifecycle expiration for WAL-G backup objects"
  type        = number
  default     = 30

  validation {
    condition     = var.backup_retention_days >= 7
    error_message = "backup_retention_days must be at least 7 so at least one weekly restore point survives."
  }
}

variable "backup_force_destroy" {
  description = "Allow terraform destroy to delete backup objects. Set false for long-lived environments."
  type        = bool
  default     = true
}

variable "route53_zone_id" {
  description = "Optional existing Route53 public hosted zone ID for a stable API DNS name"
  type        = string
  default     = ""
}

variable "api_dns_name" {
  description = "Optional API DNS name within route53_zone_id, e.g. scheduler.example.com"
  type        = string
  default     = ""
}
