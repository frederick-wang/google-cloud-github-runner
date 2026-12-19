---
status: accepted
---

# Keyless cross-project worker pools and stateless runner naming

A single control-plane Cloud Run service account provisions VMs across multiple GCP projects and Google Accounts via cross-project IAM, encoding each pool key into the GCE instance name (`gcp-runner-<pool_key>-<uuid16>`) for stateless deletion on `workflow_job.completed`.

## Context

Running a separate Cloud Run manager per Google Account or per GitHub App multiplies operational drift and cost. At the same time, GitHub Actions JIT runners do not bind `workflow_job.id` 1:1 to the VM spawned for that job; on `workflow_job.completed`, only `workflow_job.runner_name` identifies which VM ran the job.

## Considered Options

- **Per-project Service Account JSON keys in Secret Manager**: introduces long-lived static private keys, rotation burden, and breaks under post-May 2024 GCP Organization policies enforcing `iam.managed.disableServiceAccountKeyCreation`.
- **Database lookup table mapping `runner_name -> (project, zone)`**: adds a write and read dependency on every queued and completed webhook and leaks VMs if a mapping write fails.
- **Keyless cross-project IAM + `pool_key` encoded in `runner_name` (chosen)**: zero static keys; each worker VM attaches its own local `github-runners@<worker-project>` service account so `constraints/iam.disableCrossProjectServiceAccountUsage` is not triggered; `completed` webhooks extract `pool_key` deterministically without a database read.

## Consequences

- `pool_key` values are immutable (`^[a-z0-9]{1,12}$`, excluding `dependabot`) and retired pools must remain archived in `pools.json` until their in-flight VMs drain to zero.
- Worker projects inside post-May 2024 Google Workspace Organizations enforcing `iam.allowedPolicyMemberDomains` require an allowlist exception for the control-plane service account.
- Multiple private GitHub Apps remain private and route to the single control plane via `/webhook/<app_key>` (verified by per-App HMAC secret and `payload.installation.id`), avoiding the broader attack surface of a public GitHub App.
