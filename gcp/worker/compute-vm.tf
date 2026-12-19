locals {
  github_runners_types_map = {
    for type in var.github_runners_types : type.name => type
  }
}

module "github-runners-vm-templates" {
  source   = "git::https://github.com/GoogleCloudPlatform/cloud-foundation-fabric//modules/compute-vm?ref=v53.0.0"
  for_each = local.github_runners_types_map

  project_id = module.project.project_id
  zone       = "${var.region}-${var.zone}"

  name          = each.value.name
  description   = "GitHub Actions runner worker template (${upper(each.value.arch)}), ${each.value.vcpu} vCPU, ${each.value.memory} GB memory, ${each.value.disk_size} GB disk (Terraform-managed)"
  instance_type = each.value.instance_type

  network_interfaces = [{
    network    = module.vpc-github-runners.self_link
    subnetwork = module.vpc-github-runners.subnet_self_links["${var.region}/subnet-github-runners-${local.region_shortnames[var.region]}"]
    nat        = var.runner_enable_external_ip
  }]

  boot_disk = {
    initialize_params = {
      image                  = "projects/${var.source_image_project_id}/global/images/family/${each.value.image}"
      type                   = each.value.disk_type
      size                   = each.value.disk_size
      provisioned_iops       = each.value.disk_provisioned_iops
      provisioned_throughput = each.value.disk_provisioned_throughput
    }
  }

  options = {
    spot               = each.value.spot
    termination_action = "DELETE"
    max_run_duration = {
      seconds = var.github_runners_max_run_duration
    }
  }

  service_account = {
    auto_create = false
    email       = module.service-account-compute-vm-github-runners.email
  }

  metadata = {
    startup-script = "# Overwritten by the GitHub Actions Runners manager during creation."
  }

  create_template = {
    regional = true
  }

  depends_on = [
    time_sleep.wait_for_service_account_compute_vm
  ]
}
