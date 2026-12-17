variable "source_project_id" {
  type     = string
  nullable = false

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.source_project_id))
    error_message = "Supply the source project ID, not a project number."
  }
}

variable "backup_project_id" {
  type     = string
  nullable = false

  validation {
    condition = (
      can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.backup_project_id)) &&
      var.backup_project_id != var.source_project_id
    )
    error_message = "Supply a canonical backup project ID different from the source project."
  }
}

variable "bucket_name" {
  type     = string
  nullable = false
}

variable "location" {
  type     = string
  nullable = false
}

variable "storage_class" {
  type     = string
  nullable = false
}

variable "soft_delete_seconds" {
  type     = number
  nullable = false

  validation {
    condition     = var.soft_delete_seconds >= 604800 && var.soft_delete_seconds <= 7776000 && floor(var.soft_delete_seconds) == var.soft_delete_seconds
    error_message = "Choose an integer soft-delete duration of 7–90 days."
  }
}

variable "export_initiator_member" {
  description = "Existing authorized export operator; used only to distinguish the backup reader."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^(user|serviceAccount):[^[:space:]@]+@[^[:space:]@]+$", var.export_initiator_member))
    error_message = "Supply an already authorized export operator as a user or service-account IAM member."
  }
}

variable "backup_reader_member" {
  type     = string
  nullable = false

  validation {
    condition = (
      can(regex("^(user|serviceAccount):[^[:space:]@]+@[^[:space:]@]+$", var.backup_reader_member)) &&
      lower(var.backup_reader_member) != lower(var.export_initiator_member) &&
      (startswith(var.backup_reader_member, "user:") ||
      endswith(var.backup_reader_member, "@${var.backup_project_id}.iam.gserviceaccount.com"))
    )
    error_message = "Supply an independent user or backup-project service account, distinct from the existing export operator."
  }
}
