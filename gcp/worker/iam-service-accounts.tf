# Local VM runtime service account in the worker project.
# Attaching a worker-local SA satisfies constraints/iam.disableCrossProjectServiceAccountUsage.
module "service-account-compute-vm-github-runners" {
  source       = "git::https://github.com/GoogleCloudPlatform/cloud-foundation-fabric//modules/iam-service-account?ref=v53.0.0"
  project_id   = module.project.project_id
  name         = "github-runners"
  display_name = "Compute VM - GitHub Actions Runners worker (Terraform managed)"
  iam = {
    "roles/iam.serviceAccountUser" = [
      "serviceAccount:${var.control_plane_service_account_email}"
    ]
  }
  iam_project_roles = {
    (module.project.project_id) = [
      "roles/logging.logWriter",
      "roles/monitoring.metricWriter",
    ]
  }
}

# Least-privilege cross-project Compute Engine access for the control-plane manager SA.
resource "google_project_iam_member" "control_plane_compute_admin" {
  project = module.project.project_id
  role    = "roles/compute.instanceAdmin.v1"
  member  = "serviceAccount:${var.control_plane_service_account_email}"
}

resource "time_sleep" "wait_for_service_account_compute_vm" {
  depends_on = [
    module.service-account-compute-vm-github-runners,
    google_project_iam_member.control_plane_compute_admin,
  ]
  create_duration = "30s"
}
