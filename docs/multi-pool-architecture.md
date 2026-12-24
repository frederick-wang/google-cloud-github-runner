# Multi-Account Worker Pools & Admin Panel

This control plane supports dispatching ephemeral GitHub Actions runners across multiple GCP projects (under one or more Google Accounts / Cloud Billing Accounts) and multiple private GitHub Apps from a single scale-to-zero Cloud Run service.

## Architecture

```text
GitHub Apps (1..N private Apps)
  └── POST /webhook/<app_key> (per-App HMAC + installation.id check)
        └── Control-Plane Cloud Run (minScale=0, cpu_idle=true, startup_cpu_boost=true)
              ├── PoolStore (isolated gh-config GCS bucket)
              │     ├── pools.json           (weights, zones, enabled/archived, analytics flag)
              │     ├── pending.json         (inflight GCE ops, queued retries, per-app watermarks)
              │     ├── reconcile_lease.json (cross-instance CAS lease for maxScale > 1)
              │     └── claims/*.json        (per-job cross-instance dedupe claims, 1-day lifecycle TTL)
              ├── Direct GCE REST v1 (AuthorizedSession, keyless cross-project IAM)
              │     ├── Worker Pool A (Project A, zones a/b/c, local VM SA)
              │     └── Worker Pool B (Project B, zones a/b/c, local VM SA)
              └── Opt-in Firestore REST v1 analytics (disabled by default)
```

## Configuration

### Multiple Private GitHub Apps (`GITHUB_APPS_JSON`)

When unset, the service uses the standard single-App `GITHUB_APP_ID`, `GITHUB_INSTALLATION_ID`, `GITHUB_PRIVATE_KEY`, and `GITHUB_WEBHOOK_SECRET` variables.

To serve both a personal account and one or more organizations on one Cloud Run service, set `GITHUB_APPS_JSON` (preferably mounted from Secret Manager):

```json
[
  {
    "key": "personal",
    "app_id": "100001",
    "installation_id": "200001",
    "private_key": "-----BEGIN RSA PRIVATE KEY-----\n...",
    "webhook_secret": "replace-with-strong-secret-1",
    "runner_group": ""
  },
  {
    "key": "org",
    "app_id": "100002",
    "installation_id": "200002",
    "private_key": "-----BEGIN RSA PRIVATE KEY-----\n...",
    "webhook_secret": "replace-with-strong-secret-2",
    "runner_group": ""
  }
]
```

Point each private GitHub App's webhook URL to `https://<cloud-run-url>/webhook/<key>`.

To add or remove GitHub Apps directly from `/admin` with hot-reload (zero Cloud Run restart), set `GITHUB_APPS_SECRET=github-apps-json` on the Cloud Run service and grant the control-plane service account both `roles/secretmanager.secretAccessor` and `roles/secretmanager.secretVersionAdder` on that single secret only:

```bash
gcloud secrets add-iam-policy-binding github-apps-json \
  --project=<control-plane-project> \
  --member=serviceAccount:github-runners-manager@<control-plane-project>.iam.gserviceaccount.com \
  --role=roles/secretmanager.secretVersionAdder
```

### Weighted Pools (`pools.json`)

Set `POOL_CONFIG_BUCKET` to the control plane's isolated `gh-config-*` GCS bucket (or `POOL_CONFIG_PATH` locally).

| Pool Setting | Behavior |
|---|---|
| `enabled: true`, `weight > 0` | Weighted random target selection proportional to `weight`, with automatic failover across remaining pools and same-region zones |
| `enabled: true`, `weight: 0` | Standby spillover pool used only when all positive-weight pools are exhausted or in cooldown |
| `enabled: false` | Paused for new jobs; running VMs still clean up normally on `workflow_job.completed` |
| `archived: true` | Retired pool kept in the registry so in-flight VMs still resolve `pool_key` on completion |

### Adding a Worker Project

Use [`gcp/worker/`](../gcp/worker/README.md) to provision VPC, Cloud NAT, local VM service account, keyless cross-project IAM bindings (`roles/compute.instanceAdmin.v1` and `roles/iam.serviceAccountUser`), and regional templates pointing at the control plane's custom image family.

### Admin Panel (`/admin`)

Configure `ADMIN_PASSWORD` (must not match `GOOGLE_CLOUD_PROJECT`) and a stable `SECRET_KEY`. The panel supports Chinese/English switching, custom hover/focus tooltips, smart 10-second live auto-refresh (paused while editing or when the tab is hidden), responsive mobile/desktop layouts, inline weight/zone/template editing, guided keyless pool onboarding with pre-flight IAM/template verification, active VM termination, manual reconcile, and the opt-in Firestore analytics toggle. The admin session slides on activity: authenticated requests renew the signed cookie at most once every 15 minutes with a 24-hour idle lifetime, so a visible dashboard tab stays signed in while a hidden tab pauses polling and expires after 24 hours without requests. When a session genuinely expires, the dashboard navigates to the login page instead of stopping on a dead-end expired state; an open dialog or dirty form keeps the page and shows the expired state so typed input is preserved.

To enable optional Firestore analytics on the control-plane project (worker projects do not need Firestore because the control plane centralizes all event writes in one free-tier `(default)` database):

```bash
gcloud services enable firestore.googleapis.com --project=<control-plane-project>
gcloud firestore databases create --project=<control-plane-project> --location=<region> --type=firestore-native
gcloud projects add-iam-policy-binding <control-plane-project> \
  --member=serviceAccount:github-runners-manager@<control-plane-project>.iam.gserviceaccount.com \
  --role=roles/datastore.user
```

### Cloud Scheduler OIDC Reconcile & Secret Manager Wiring

Terraform (`gcp/cloud-scheduler.tf`, `gcp/iam-service-accounts.tf`, `gcp/cloud-run.tf`, `gcp/secret-manager.tf`) codifies:

- A dedicated least-privilege Cloud Scheduler OIDC service account (`github-runner-scheduler@<project>.iam.gserviceaccount.com`) with `roles/iam.serviceAccountTokenCreator` granted to the project's Cloud Scheduler service agent (`service-<project-number>@gcp-sa-cloudscheduler.iam.gserviceaccount.com`).
- A regional `google_cloud_scheduler_job` (`github-runner-reconcile-<region-short>`) firing `POST /reconcile` every minute (`attempt_deadline = 180s`, handler bounded to `150s` with 60s lease heartbeat renewal) with a verified OIDC ID token whose `audience` matches `RECONCILE_OIDC_AUDIENCE`.
- Secret Manager mounts (`admin_password_secret`, `setup_password_secret`, `secret_key_secret`, `github_apps_secret` mounted as `GITHUB_APPS_JSON` and referenced by `GITHUB_APPS_SECRET`) using least-privilege `roles/secretmanager.secretAccessor` / `roles/secretmanager.secretVersionAdder` bindings, without seeding placeholder `"initial secret"` versions for pre-populated secrets.

### Terraform Import & Alignment Checklist for Existing Deployments

Before running `terraform apply` against a live deployment whose Secret Manager mounts, Cloud Scheduler job, or scheduler service account were configured out-of-band (such as `github-runners-manager-ae2`), align state and `terraform.tfvars` first so Terraform does not overwrite live configuration:

1. Populate `terraform.tfvars` with the live Secret Manager secret IDs and URLs:
   ```hcl
   admin_password_secret   = "runner-admin-password"
   setup_password_secret   = "runner-admin-password"
   secret_key_secret       = "runner-secret-key"
   github_apps_secret      = "github-apps-json"
   public_base_url         = "https://<live-cloud-run-url>"
   reconcile_oidc_audience = "https://<live-cloud-run-url>/reconcile"
   ```
2. Import any pre-existing Cloud Scheduler job and OIDC service account created outside Terraform:
   ```bash
   terraform -chdir=gcp import 'module.service-account-cloud-scheduler-reconcile.google_service_account.service_account[0]' \
     projects/<project-id>/serviceAccounts/github-runner-scheduler@<project-id>.iam.gserviceaccount.com
   terraform -chdir=gcp import google_cloud_scheduler_job.reconcile \
     projects/<project-id>/locations/<region>/jobs/github-runner-reconcile-<region-short>
   ```
3. Run `terraform -chdir=gcp plan` and verify there are no destructive replacements on `module.cloud_run_github_runners_manager`, Secret Manager secrets, or `google_cloud_scheduler_job.reconcile` before applying.

## Architecture Decision Records

- [ADR-0001: Direct Compute Engine REST client and scale-to-zero Cloud Run](./adr/0001-direct-rest-and-scale-to-zero-control-plane.md)
- [ADR-0002: Bounded fast-path webhooks and pending-driven reconcile over Cloud Tasks](./adr/0002-fast-path-webhook-and-pending-reconcile-over-cloud-tasks.md)
- [ADR-0003: Keyless cross-project worker pools and stateless runner naming](./adr/0003-keyless-cross-project-pools-and-stateless-runner-naming.md)
- [ADR-0004: Isolated GCS bucket for pool config and opt-in Firestore analytics](./adr/0004-isolated-gcs-config-and-opt-in-firestore-analytics.md)
