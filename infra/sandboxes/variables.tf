variable "sandbox_project_id" {
  description = "The project sandboxes run in: network, firewall, accounts, and later VMs, disks and images."
  type        = string
}

variable "project_id" {
  description = "The app's project. It keeps what must outlive a suspended sandbox project."
  type        = string
}

variable "region" {
  type    = string
  default = "us-east1"
}

variable "environment_name" { type = string }

variable "api_service_account" {
  description = "Email of the main VM's runtime account, which the API and worker run as."
  type        = string
}

# No default: people's logins come from TF_VAR_launcher_token_creators, never a committed file.
variable "launcher_token_creators" {
  description = "Principals besides the API that may act as the sandbox launcher."
  type        = set(string)
}

variable "gateway_outside_port" {
  description = "Where the gateway machine takes requests from the load balancer."
  type        = number
  default     = 8080
}

variable "gateway_inside_port" {
  description = "Where the gateway machine takes requests from sandboxes."
  type        = number
  default     = 8443
}
