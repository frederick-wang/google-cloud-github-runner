# Multi-Account Worker Pools & Admin Panel

This control plane supports dispatching ephemeral GitHub Actions runners across multiple GCP projects (under one or more Google Accounts / Cloud Billing Accounts) and multiple private GitHub Apps from a single scale-to-zero Cloud Run service.

## Architecture

```text
GitHub Apps (1..N private Apps)
  └── POST /webhook/<app_key> (per-App HMAC + installation.id check)
        └── Control-Plane Cloud Run (minScale=0, cpu_idle=true, startup_cpu_boost=true)
              ├── PoolStore (isolated gh-config GCS bucket)
              │     ├── pools.json   (weights, zones, enabled/archived, analytics flag)
              │     └── pending.json (inflight GCE ops + queued retries, no JIT plaintext)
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

Configure `ADMIN_PASSWORD` (must not match `GOOGLE_CLOUD_PROJECT`) and a stable `SECRET_KEY`. The panel supports Chinese/English switching, custom hover/focus tooltips, smart 10-second live auto-refresh (paused while editing or when the tab is hidden), responsive mobile/desktop layouts, inline weight/zone/template editing, guided keyless pool onboarding with pre-flight IAM/template verification, active VM termination, manual reconcile, and the opt-in Firestore analytics toggle.

To enable optional Firestore analytics on the control-plane project (worker projects do not need Firestore because the control plane centralizes all event writes in one free-tier `(default)` database):

```bash
gcloud services enable firestore.googleapis.com --project=<control-plane-project>
gcloud firestore databases create --project=<control-plane-project> --location=<region> --type=firestore-native
gcloud projects add-iam-policy-binding <control-plane-project> \
  --member=serviceAccount:github-runners-manager@<control-plane-project>.iam.gserviceaccount.com \
  --role=roles/datastore.user
```

## Architecture Decision Records

- [ADR-0001: Direct Compute Engine REST client and scale-to-zero Cloud Run](./adr/0001-direct-rest-and-scale-to-zero-control-plane.md)
- [ADR-0002: Bounded fast-path webhooks and pending-driven reconcile over Cloud Tasks](./adr/0002-fast-path-webhook-and-pending-reconcile-over-cloud-tasks.md)
- [ADR-0003: Keyless cross-project worker pools and stateless runner naming](./adr/0003-keyless-cross-project-pools-and-stateless-runner-naming.md)
- [ADR-0004: Isolated GCS bucket for pool config and opt-in Firestore analytics](./adr/0004-isolated-gcs-config-and-opt-in-firestore-analytics.md)
