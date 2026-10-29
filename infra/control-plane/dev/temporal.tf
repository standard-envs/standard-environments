module "temporal_server" {
  source = "../modules/temporal-server"

  project_id              = var.project_id
  region                  = var.region
  zone                    = "${var.region}-b"
  environment_name        = "dev"
  machine_type            = "e2-standard-2"
  cloud_sql_instance_name = module.ge_database.instance_name
  allowed_client_cidrs    = [local.app_subnet_cidr]

  depends_on = [google_project_service.required]
}

output "temporal_instance_name" {
  value = module.temporal_server.instance_name
}

output "temporal_zone" {
  value = module.temporal_server.zone
}

output "temporal_database_user" {
  value = module.temporal_server.database_user
}

output "temporal_tailscale_authkey_secret" {
  value = module.temporal_server.tailscale_authkey_secret
}

output "temporal_tls_secret_prefix" {
  value = module.temporal_server.tls_secret_prefix
}
