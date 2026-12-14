output "aws_region" {
  value = var.aws_region
}

output "node_ids" {
  value = { for name, node in aws_instance.node : name => node.id }
}

output "node_private_ips" {
  value = { for name, node in aws_instance.node : name => node.private_ip }
}

output "node_public_ips" {
  value = { for name, node in aws_instance.node : name => node.public_ip }
}

output "node_availability_zones" {
  value = { for name, node in aws_instance.node : name => node.availability_zone }
}

output "api_url" {
  description = "Internal HAProxy endpoint on node1 (VPC-only)"
  value       = "http://${aws_instance.node["node1"].private_ip}:8080"
}

output "api_urls" {
  description = "Per-node HAProxy HTTP listeners (VPC-only; use api_https_urls for clients)"
  value = {
    for name, node in aws_instance.node :
    name => "http://${node.private_ip}:8080"
  }
}

output "api_https_urls" {
  description = "Per-node nginx HTTPS entry points (TLS terminated on each node)"
  value = {
    for name, node in aws_instance.node :
    name => "https://${node.public_ip}:8443"
  }
}

output "artifact_bucket" {
  value = aws_s3_bucket.artifacts.bucket
}

output "backup_bucket" {
  description = "S3 bucket holding WAL-G base backups and WAL segments"
  value       = aws_s3_bucket.backups.bucket
}

output "walg_s3_prefix" {
  description = "WAL-G S3 prefix used by the Patroni backup timer"
  value       = "s3://${aws_s3_bucket.backups.bucket}/wal"
}

output "api_dns_url" {
  description = "Stable HTTPS endpoint when Route53 is enabled; empty otherwise"
  value       = local.enable_dns ? "https://${var.api_dns_name}:8443" : ""
}

output "api_dns_name" {
  description = "Configured API DNS name, or empty when Route53 is disabled"
  value       = var.api_dns_name
}

output "allowed_cidr" {
  value = var.allowed_cidr
}

output "ssm_commands" {
  value = {
    for name, node in aws_instance.node :
    name => "aws ssm start-session --target ${node.id} --region ${var.aws_region}"
  }
}
