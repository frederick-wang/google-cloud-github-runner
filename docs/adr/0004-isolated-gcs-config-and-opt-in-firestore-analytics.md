---
status: accepted
---

# Isolated GCS bucket for pool config and opt-in Firestore analytics

Mutable worker-pool configuration (`pools.json`) and pending state (`pending.json`) live in a dedicated control-plane GCS bucket (`gh-config-*`), while historical routing telemetry uses an opt-in Firestore Native REST client disabled by default.

## Context

The existing three GCS buckets in `gcp/gcs.tf` are unsuitable for runtime control-plane state: `gh-iac-*` stores Terraform state, `build-*` enforces a 2-day auto-delete lifecycle rule, and `gh-start-*` grants `roles/storage.objectViewer` to the runner VM service account where untrusted workflow code runs with passwordless `sudo`. Storing mutable weights in Secret Manager accrues per-version fees and previously relied on `os._exit(1)` container restarts.

## Considered Options

- **Reuse existing `gh-start-*` or `build-*` buckets**: rejected due to untrusted VM read access and 2-day lifecycle deletion.
- **Require Firestore Native for all deployments**: rejected because single-project and minimalist users should not need to provision a database just to store a 1 KB routing file.
- **Dedicated `gh-config-*` GCS bucket with `ifGenerationMatch` + opt-in Firestore REST v1 analytics (chosen)**: zero extra GCP services required by default; Cloud Run manager SA is the sole principal with access; enabling analytics in `/admin` probes the `(default)` Firestore database and prunes old records beyond 500 via ordinary REST `DELETE` calls (free daily quota) instead of paid TTL deletes.

## Consequences

- Multi-pool deployments remain $0/month for config storage and $0/month for opt-in analytics within Firestore's daily free quota (50k reads, 20k writes, 20k deletes).
- Disabling analytics stops all Firestore REST traffic immediately with no schema or IAM teardown required.
