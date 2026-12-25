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

# Deploy passes both from secrets (alarms.tf). No default, as for every value it passes, and an
# empty address is not caught, as in the control plane.
variable "alert_email" {
  description = "Where the sandbox alarm emails: the address the app's alerts go to."
  type        = string
}

variable "sandbox_egress_alarm_bytes" {
  description = "Bytes one sandbox VM may send in 24 hours before the alarm emails; empty makes none."
  type        = string
  sensitive   = true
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

variable "deployer_account" {
  description = "Email of the release workflow's deployer service account."
  type        = string
}

variable "gateway_enabled" {
  description = "Create the sandbox gateway template, load balancer, certificate, DNS and deployer grants."
  type        = bool
  default     = false
}

variable "gateway_zones" {
  description = "Zones hosting unmanaged sandbox gateway instance groups inside var.region."
  type        = list(string)
  default     = ["us-east1-b"]
  validation {
    condition     = length(var.gateway_zones) > 0 && length(distinct(var.gateway_zones)) == length(var.gateway_zones)
    error_message = "gateway_zones must be non-empty and contain distinct zones."
  }
}

variable "gateway_domain" {
  description = "Public HTTPS hostname served by the sandbox gateway load balancer."
  type        = string
  default     = ""
}

variable "gateway_audience" {
  description = "Public web origin used as the gateway's Google ID token audience."
  type        = string
  default     = ""
}

variable "gateway_internal_seed_ip" {
  description = "Unused address in the gateway subnet for the initial private DNS record."
  type        = string
  default     = "10.125.16.10"
}

# As in infra/gcpbatch: each deployment pulls its own subscription (events.tf).
variable "event_deployments" {
  type    = set(string)
  default = ["prod"]
  validation {
    condition     = alltrue([for d in var.event_deployments : can(regex("^[a-z][a-z0-9-]*$", d))])
    error_message = "event_deployments must be lowercase deployment names (letters, digits, hyphens)."
  }
}
