module "project" {
  source        = "git::https://github.com/GoogleCloudPlatform/cloud-foundation-fabric//modules/project?ref=v53.0.0"
  name          = var.project_id
  project_reuse = {}
  services      = var.apis
}
