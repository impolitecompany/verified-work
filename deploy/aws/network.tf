# Network: either a small VPC made here, or subnets the caller passes in.
#
# Cost decision: there is no NAT gateway. The task runs in a public subnet with a public IPv4
# address and a security group that has no inbound rule, so it can reach the internet (the
# blockchain RPC node, model APIs, KMS, Secrets Manager, ECR, CloudWatch Logs, Cloudflare) and
# nothing on the internet can open a connection to it. The database sits in subnets whose route
# table has no route out of the VPC.

data "aws_availability_zones" "available" {
  count = var.create_vpc ? 1 : 0
  state = "available"

  filter {
    name   = "opt-in-status"
    values = ["opt-in-not-required"]
  }
}

locals {
  azs = var.create_vpc ? slice(data.aws_availability_zones.available[0].names, 0, 2) : []

  vpc_id          = var.create_vpc ? aws_vpc.this[0].id : var.vpc_id
  task_subnet_ids = var.create_vpc ? aws_subnet.public[*].id : var.task_subnet_ids
  db_subnet_ids   = var.create_vpc ? aws_subnet.private[*].id : var.db_subnet_ids
}

resource "aws_vpc" "this" {
  count = var.create_vpc ? 1 : 0

  cidr_block           = var.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = merge(var.tags, { Name = var.name })
}

resource "aws_internet_gateway" "this" {
  count = var.create_vpc ? 1 : 0

  vpc_id = aws_vpc.this[0].id
  tags   = merge(var.tags, { Name = var.name })
}

# Public subnets hold the task only. Addresses are not handed out by default; the ECS service
# asks for one explicitly.
resource "aws_subnet" "public" {
  count = var.create_vpc ? 2 : 0

  vpc_id                  = aws_vpc.this[0].id
  availability_zone       = local.azs[count.index]
  cidr_block              = cidrsubnet(var.vpc_cidr, 4, count.index)
  map_public_ip_on_launch = false

  tags = merge(var.tags, { Name = "${var.name}-public-${local.azs[count.index]}" })
}

resource "aws_route_table" "public" {
  count = var.create_vpc ? 1 : 0

  vpc_id = aws_vpc.this[0].id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.this[0].id
  }

  tags = merge(var.tags, { Name = "${var.name}-public" })
}

resource "aws_route_table_association" "public" {
  count = var.create_vpc ? 2 : 0

  subnet_id      = aws_subnet.public[count.index].id
  route_table_id = aws_route_table.public[0].id
}

# Private subnets hold the database only. Their route table has the local route and nothing else.
resource "aws_subnet" "private" {
  count = var.create_vpc ? 2 : 0

  vpc_id            = aws_vpc.this[0].id
  availability_zone = local.azs[count.index]
  cidr_block        = cidrsubnet(var.vpc_cidr, 4, count.index + 2)

  tags = merge(var.tags, { Name = "${var.name}-private-${local.azs[count.index]}" })
}

resource "aws_route_table" "private" {
  count = var.create_vpc ? 1 : 0

  vpc_id = aws_vpc.this[0].id
  tags   = merge(var.tags, { Name = "${var.name}-private" })
}

resource "aws_route_table_association" "private" {
  count = var.create_vpc ? 2 : 0

  subnet_id      = aws_subnet.private[count.index].id
  route_table_id = aws_route_table.private[0].id
}

# ---------------------------------------------------------------------------------------------
# Security groups
# ---------------------------------------------------------------------------------------------

# The task: no inbound rule at all. Requests arrive over the connection that cloudflared opens
# outwards to Cloudflare.
resource "aws_security_group" "task" {
  name        = "${var.name}-task"
  description = "Service task: no inbound, all outbound"
  vpc_id      = local.vpc_id

  tags = merge(var.tags, { Name = "${var.name}-task" })

  lifecycle {
    precondition {
      condition     = var.create_vpc || (var.vpc_id != null && length(var.task_subnet_ids) > 0 && length(var.db_subnet_ids) >= 2)
      error_message = "With create_vpc = false, set vpc_id, at least one task subnet and at least two database subnets."
    }
  }
}

# Outbound is open because the destinations are not fixed: an RPC node and model APIs chosen by
# configuration, cloudflared on port 7844 (TCP and UDP), AWS APIs on 443, the database on 5432.
resource "aws_vpc_security_group_egress_rule" "task_all" {
  security_group_id = aws_security_group.task.id
  description       = "All outbound"
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

# The database: reachable from the task's security group on the Postgres port and from nowhere
# else. It has no outbound rule.
resource "aws_security_group" "db" {
  name        = "${var.name}-db"
  description = "Database: Postgres from the service task only"
  vpc_id      = local.vpc_id

  tags = merge(var.tags, { Name = "${var.name}-db" })
}

resource "aws_vpc_security_group_ingress_rule" "db_from_task" {
  security_group_id            = aws_security_group.db.id
  description                  = "Postgres from the service task"
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  referenced_security_group_id = aws_security_group.task.id
}
