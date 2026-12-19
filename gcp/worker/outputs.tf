output "project_id" {
  description = "Worker GCP project ID"
  value       = module.project.project_id
}

output "region" {
  description = "Worker GCP region"
  value       = var.region
}

output "runner_service_account_email" {
  description = "Worker VM runtime service account email"
  value       = module.service-account-compute-vm-github-runners.email
}

output "template_names" {
  description = "Provisioned regional instance template names"
  value       = { for k, m in module.github-runners-vm-templates : k => m.template_name }
}
