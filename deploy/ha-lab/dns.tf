# Optional stable entry point: Route53 multivalue A records for every nginx
# node, each protected by an HTTP health check on :8081/health.
#
# This is deliberately opt-in because it requires an existing public hosted
# zone. When disabled, the per-node HTTPS endpoints remain available. For a
# managed production endpoint, put an NLB/ALB with an ACM certificate in front
# of the three nginx nodes instead.

locals {
  enable_dns = var.route53_zone_id != "" && var.api_dns_name != ""
  dns_nodes  = local.enable_dns ? aws_instance.node : {}
}

resource "aws_route53_health_check" "node" {
  for_each = local.dns_nodes

  ip_address        = each.value.public_ip
  port              = 8081
  type              = "HTTP"
  resource_path     = "/health"
  failure_threshold = 2
  request_interval  = 10

  tags = merge(local.tags, {
    Name = "${var.name}-${each.key}-health"
  })
}

resource "aws_route53_record" "api" {
  for_each = local.dns_nodes

  zone_id = var.route53_zone_id
  name    = var.api_dns_name
  type    = "A"
  ttl     = 30

  set_identifier                   = each.key
  health_check_id                  = aws_route53_health_check.node[each.key].id
  records                          = [each.value.public_ip]
  multivalue_answer_routing_policy = true
  allow_overwrite                  = true
}
