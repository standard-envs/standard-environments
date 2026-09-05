variable "project_id" {
  type = string
}

variable "region" {
  type = string
}

variable "tier" {
  type = string
}

variable "disk_size_gb" {
  type = number
}

variable "backup_start_time" {
  type = string
}

variable "operator_impersonator_member" {
  type = string
}

variable "database_collation" {
  type = string
}
