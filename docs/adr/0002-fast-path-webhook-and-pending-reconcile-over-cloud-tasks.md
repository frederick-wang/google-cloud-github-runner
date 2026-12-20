---
status: accepted
---

# Bounded fast-path webhooks and pending-driven reconcile over Cloud Tasks

Incoming `workflow_job.queued` webhooks attempt non-blocking GCE inserts within a 5.5-second monotonic budget and persist lightweight `inflight_op` / `queued_retry` metadata in `pending.json` instead of introducing Cloud Tasks or blocking on `operation.result()`.

## Context

GitHub enforces a 10-second webhook response timeout and does not automatically redeliver failed deliveries. Calling `zoneOperations.wait` synchronously inside `/webhook` risks exceeding 10 seconds and, because a client timeout does not cancel the GCE operation, causes premature JIT runner deletion and duplicate VM leaks. Meanwhile, under Cloud Run request-based billing (`cpu_idle = true`), post-response Python background threads are throttled.

## Considered Options

- **Synchronous `zoneOperations.wait` failover inside `/webhook`**: rejected because timeouts leave the GCE operation running while deleting the JIT registration and spawning a second VM in another pool.
- **Cloud Tasks worker queue + external state store**: provides durable async dispatch, but adds an extra queue hop and IAM/queue provisioning to the 99% happy path and still needs idempotent state coordination for retries and sweeps.
- **Fast-path non-blocking `/webhook` + Cloud Scheduler OIDC `/reconcile` + GCS `reconcile_lease.json` + 5-minute `GET /app/hook/deliveries` redelivery (chosen)**: normal jobs spawn in ~1 s with request-id and `job_id` deduplication; synchronous 4xx quota/stockout rejections fail over within 5.5 s; async operation errors are resolved on the next 1-minute `/reconcile` tick only after GCE reports `status == DONE` with an explicit error; `pending.json` updates merge by entry identity under `ifGenerationMatch` CAS; and missed webhooks are recovered via unfiltered `Link`-paginated App-JWT delivery scans advancing per-app watermarks to `cutoff = now - 20s`.

## Consequences

- `pending.json` stores only operation/job metadata, per-app sweep/delivery watermarks, and bounded redelivery attempt counts — never plaintext `encoded_jit_config`.
- Cross-instance mutual exclusion across `max_instance_count > 1` Cloud Run containers uses a separate GCS `reconcile_lease.json` object with `ifGenerationMatch` CAS, 60s heartbeat renewal, and TTL expiry (inside a 150s scheduled `/reconcile` budget), plus per-job `claims/*.json` CAS objects (1-day GCS lifecycle TTL) so neither leases nor job deduplication contend with `pending.json`.
- Cloud Scheduler invokes `POST /reconcile` strictly with a dedicated least-privilege OIDC service account verified by signature, audience, `iss`, `email`, and `email_verified`.
- Webhook delivery scans clamp `last_delivery_cutoff` to the earliest transient `POST /attempts` failure timestamp (bounded by a 30-minute max hold) and, on `MAX_DELIVERY_PAGES` truncation, hold the watermark until an immediate fallback queued-job sweep completes cleanly so neither failed deliveries are skipped nor bursty apps livelock.
- While an inflight GCE operation remains `PENDING` or `RUNNING` (including after a `/wait` timeout), `/reconcile` keeps it tracked in `inflight_ops` and counts it toward booting capacity instead of deleting the JIT registration or double-spawning.
- When all worker pools are exhausted simultaneously, retry latency is up to 1 minute (one Cloud Scheduler tick).
