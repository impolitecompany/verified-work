# Secret containers. Terraform creates the secrets empty; the operator writes the values with
# `aws secretsmanager put-secret-value`, so those values never enter the Terraform state. The
# one exception is the database URL in database.tf, which Terraform has to compose.
#
# A task cannot start while a secret it references has no value. Put every value in before
# setting desired_count to 1.

resource "aws_secretsmanager_secret" "app" {
  for_each = var.secrets

  name                    = "${var.name}/${each.key}"
  description             = "Injected into the service as ${each.value} (value set outside Terraform)"
  recovery_window_in_days = var.secret_recovery_window_days
  tags                    = var.tags
}

# The token of a remotely-managed Cloudflare Tunnel. It lets its holder serve the tunnel's
# hostnames, so it is a secret like the others.
resource "aws_secretsmanager_secret" "tunnel_token" {
  count = var.enable_cloudflare_tunnel ? 1 : 0

  name                    = "${var.name}/cloudflare-tunnel-token"
  description             = "Cloudflare Tunnel token for the cloudflared sidecar (value set outside Terraform)"
  recovery_window_in_days = var.secret_recovery_window_days
  tags                    = var.tags
}
