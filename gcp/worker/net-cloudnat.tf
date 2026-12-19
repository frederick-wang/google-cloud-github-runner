module "nat-github-runners" {
  count          = var.runner_enable_external_ip ? 0 : 1
  source         = "git::https://github.com/GoogleCloudPlatform/cloud-foundation-fabric//modules/net-cloudnat?ref=v53.0.0"
  project_id     = module.project.project_id
  region         = var.region
  name           = "cloudnat-github-runners-${local.region_shortnames[var.region]}"
  router_network = module.vpc-github-runners.self_link
}
