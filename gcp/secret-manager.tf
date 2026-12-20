locals {
  default_secret_manager_config = {
    global_replica_locations = {
      (var.region) = null
    }
    iam = {
      "roles/secretmanager.secretAccessor" = [
        module.service-account-cloud-run-github-runners-manager.iam_email
      ]
      "roles/secretmanager.secretVersionAdder" = [
        module.service-account-cloud-run-github-runners-manager.iam_email
      ]
    }
    version_config = {
      # Secret Version TTL after destruction request.
      # This is a part of the delayed delete feature on Secret Version.
      # For secret with versionDestroyTtl>0,
      # version destruction doesn't happen immediately on calling destroy
      # instead the version goes to a disabled state and
      # the actual destruction happens after this TTL expires.
      destroy_ttl = "172800s" # 2 days
    }
  }
  external_accessor_secrets = toset(compact([
    var.admin_password_secret,
    var.setup_password_secret,
    var.secret_key_secret,
    var.reconcile_token_secret,
    var.github_apps_secret,
  ]))
}

# Secret Manager for storing GitHub App credentials
# https://github.com/GoogleCloudPlatform/cloud-foundation-fabric/blob/v53.0.0/modules/secret-manager/README.md
module "secret-manager" {
  source     = "git::https://github.com/GoogleCloudPlatform/cloud-foundation-fabric//modules/secret-manager?ref=v53.0.0"
  project_id = module.project.project_id
  secrets = {
    github-app-id          = local.default_secret_manager_config
    github-installation-id = local.default_secret_manager_config
    github-private-key     = local.default_secret_manager_config
    github-webhook-secret  = local.default_secret_manager_config
  }
  depends_on = [
    time_sleep.wait_for_service_account_cloud_run
  ]
}

# Create initial placeholder secret versions (will be updated with actual values)
# https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/secret_manager_secret_version
resource "google_secret_manager_secret_version" "secret-version-default" {
  for_each = module.secret-manager.ids

  secret      = each.value
  secret_data = "initial secret"
  lifecycle {
    ignore_changes = all
  }
}

# Least-privilege IAM on pre-populated external Secret Manager secrets (never seeded with placeholder values)
resource "google_secret_manager_secret_iam_member" "external_secret_accessor" {
  for_each  = local.external_accessor_secrets
  project   = module.project.project_id
  secret_id = each.value
  role      = "roles/secretmanager.secretAccessor"
  member    = module.service-account-cloud-run-github-runners-manager.iam_email
  depends_on = [
    time_sleep.wait_for_service_account_cloud_run
  ]
}

resource "google_secret_manager_secret_iam_member" "github_apps_secret_version_adder" {
  count     = var.github_apps_secret != "" ? 1 : 0
  project   = module.project.project_id
  secret_id = var.github_apps_secret
  role      = "roles/secretmanager.secretVersionAdder"
  member    = module.service-account-cloud-run-github-runners-manager.iam_email
  depends_on = [
    time_sleep.wait_for_service_account_cloud_run
  ]
}
