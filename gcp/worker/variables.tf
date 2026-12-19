variable "apis" {
  description = "Google Cloud APIs to enable on the worker project"
  type        = list(string)
  default = [
    "compute.googleapis.com",
    "iam.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
  ]
}

variable "project_id" {
  description = "Existing worker GCP project ID"
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "Invalid Google Cloud project ID."
  }
}

variable "region" {
  description = "Google Cloud region for worker runner templates and networking"
  type        = string
  default     = "us-central1"
  nullable    = false

  validation {
    condition     = can(regex("^[a-z][-a-z]+[0-9]$", var.region))
    error_message = "Invalid Google Cloud region name."
  }
}

variable "zone" {
  description = "Primary Google Cloud zone suffix (a-f) used when defining regional templates"
  type        = string
  default     = "b"
  nullable    = false

  validation {
    condition     = contains(["a", "b", "c", "d", "e", "f"], var.zone)
    error_message = "Zone suffix must be one of: a, b, c, d, e, f."
  }
}

variable "control_plane_service_account_email" {
  description = "Email of the control-plane Cloud Run service account granted cross-project VM admin access"
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\\.iam\\.gserviceaccount\\.com$", var.control_plane_service_account_email))
    error_message = "Must be a valid GCP service account email."
  }
}

variable "source_image_project_id" {
  description = "GCP project ID hosting the custom runner image family (typically the control-plane project)"
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.source_image_project_id))
    error_message = "Invalid source_image_project_id."
  }
}

variable "github_runners_internal_cidr" {
  description = "Internal IPv4 CIDR range for the worker runner subnet"
  type        = string
  default     = "100.64.0.0/16"
  nullable    = false

  validation {
    condition     = can(cidrnetmask(var.github_runners_internal_cidr)) && can(regex("^([0-9]{1,3}\\.){3}[0-9]{1,3}/[0-9]{1,2}$", var.github_runners_internal_cidr))
    error_message = "The value must be a valid IPv4 CIDR range."
  }
}

variable "runner_enable_external_ip" {
  description = "Attach ephemeral external IPv4 addresses directly to VMs instead of provisioning Cloud NAT"
  type        = bool
  default     = false
  nullable    = false
}

variable "github_runners_max_run_duration" {
  description = "Maximum runtime in seconds for worker runner VMs before Compute Engine force-deletes them"
  type        = number
  default     = 7200

  validation {
    condition     = var.github_runners_max_run_duration > 0
    error_message = "Maximum run duration must be greater than 0 seconds."
  }
}

variable "github_runners_types" {
  description = "Runner regional instance templates to provision in this worker project"
  type = list(object({
    name                        = string
    instance_type               = string
    vcpu                        = number
    memory                      = number
    disk_type                   = string
    disk_size                   = number
    disk_provisioned_iops       = optional(number, 0)
    disk_provisioned_throughput = optional(number, 0)
    image                       = string
    arch                        = string
    spot                        = optional(bool, true)
  }))
  default = [
    {
      name          = "gcp-slim"
      instance_type = "e2-medium"
      vcpu          = 2
      memory        = 4
      disk_type     = "pd-balanced"
      disk_size     = 25
      image         = "ubuntu-2404-lts-amd64"
      arch          = "amd64"
      spot          = true
    },
    {
      name          = "gcp-mid"
      instance_type = "e2-standard-4"
      vcpu          = 4
      memory        = 16
      disk_type     = "pd-ssd"
      disk_size     = 50
      image         = "ubuntu-2404-lts-amd64"
      arch          = "amd64"
      spot          = true
    },
    {
      name          = "gcp-std"
      instance_type = "e2-standard-8"
      vcpu          = 8
      memory        = 32
      disk_type     = "pd-ssd"
      disk_size     = 100
      image         = "ubuntu-2404-lts-amd64"
      arch          = "amd64"
      spot          = true
    },
  ]

  validation {
    condition = alltrue([
      for config in var.github_runners_types :
      can(regex("(^dependabot$|^gcp-[a-zA-Z0-9-]+$)", config.name))
    ])
    error_message = "All template names must start with 'gcp-' or be 'dependabot'."
  }
}
