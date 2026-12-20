# Cloud Scheduler job triggering /reconcile every minute with an OIDC ID token
# https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/cloud_scheduler_job
resource "google_cloud_scheduler_job" "reconcile" {
  project          = module.project.project_id
  name             = "github-runner-reconcile-${local.region_shortnames[var.region]}"
  description      = "Trigger GitHub Actions runner pending and sweep reconciliation every minute"
  region           = var.region
  schedule         = "* * * * *"
  time_zone        = "Etc/UTC"
  attempt_deadline = "180s"

  http_target {
    http_method = "POST"
    uri         = "${module.cloud_run_github_runners_manager.service_uri}/reconcile"

    oidc_token {
      service_account_email = module.service-account-cloud-scheduler-reconcile.email
      audience              = local.reconcile_oidc_audience
    }
  }
  depends_on = [
    module.project,
    module.service-account-cloud-scheduler-reconcile
  ]
}
