terraform {
  required_version = ">= 1.13.0"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 8.12.0, < 9.0.0"
    }
    local = {
      source  = "hashicorp/local"
      version = ">= 2.9.1, < 3.0.0"
    }
    null = {
      source  = "hashicorp/null"
      version = ">= 3.3.2, < 4.0.0"
    }
    time = {
      source  = "hashicorp/time"
      version = ">= 0.14.2, < 1.0.0"
    }
  }
}
