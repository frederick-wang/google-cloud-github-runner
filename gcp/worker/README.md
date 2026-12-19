# Worker Project Terraform Module

Provisions a lightweight GCP worker project (possibly under a different Google Account and Cloud Billing Account) that executes ephemeral GitHub Actions runner VMs dispatched by a single shared control-plane Cloud Run manager.

## Resources Created

- Worker VPC, regional subnet, IAP-only SSH firewall, and Cloud NAT (skipped when `runner_enable_external_ip = true`)
- Worker-local VM service account (`github-runners@<worker-project>.iam.gserviceaccount.com`)
- Cross-project IAM bindings granting the control-plane manager SA `roles/compute.instanceAdmin.v1` on the worker project and `roles/iam.serviceAccountUser` on the worker VM SA
- Regional Spot/Standard GCE instance templates referencing the shared custom image family from `source_image_project_id`

## Prerequisite: Cross-Project Image Access

Run once on the control-plane project that hosts the custom runner image (`SOURCE_PROJECT`), replacing `WORKER_PROJECT_NUMBER` and `CONTROL_PLANE_SA`:

```bash
gcloud projects add-iam-policy-binding "$SOURCE_PROJECT" \
  --member="serviceAccount:service-${WORKER_PROJECT_NUMBER}@compute-system.iam.gserviceaccount.com" \
  --role="roles/compute.imageUser"

gcloud projects add-iam-policy-binding "$SOURCE_PROJECT" \
  --member="serviceAccount:${WORKER_PROJECT_NUMBER}@cloudservices.gserviceaccount.com" \
  --role="roles/compute.imageUser"

gcloud projects add-iam-policy-binding "$SOURCE_PROJECT" \
  --member="serviceAccount:${CONTROL_PLANE_SA}" \
  --role="roles/compute.imageUser"
```

## Example `terraform.tfvars`

```hcl
project_id                          = "example-worker-project"
region                              = "asia-east2"
zone                                = "a"
control_plane_service_account_email = "github-runners-manager@example-control-project.iam.gserviceaccount.com"
source_image_project_id             = "example-control-project"
github_runners_max_run_duration     = 7200
```
