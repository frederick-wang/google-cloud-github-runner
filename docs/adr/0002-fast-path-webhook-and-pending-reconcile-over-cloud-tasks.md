---
status: accepted
---

# Bounded fast-path webhooks and pending-driven reconcile over Cloud Tasks

Incoming `workflow_job.queued` webhooks attempt non-blocking GCE inserts within a 5.5-second monotonic budget and persist lightweight `inflight_op` / `queued_retry` metadata in `pending.json` instead of introducing Cloud Tasks or blocking on `operation.result()`.

## Context

GitHub enforces a 10-second webhook response timeout and does not automatically redeliver failed deliveries. Calling `operation.result(timeout=...)` synchronously inside `/webhook` risks exceeding 10 seconds and, because a timeout does not cancel the GCE operation, causes premature JIT runner deletion and duplicate VM leaks. Meanwhile, under Cloud Run request-based billing (`cpu_idle = true`), post-response Python background threads are throttled.

## Considered Options

- **Synchronous `operation.result()` failover inside `/webhook`**: rejected because timeouts leave the GCE operation running while deleting the JIT registration and spawning a second VM in another pool.
- **Cloud Tasks worker queue + mandatory Firestore state machine**: clean async durability, but requires every deployer to enable Cloud Tasks, OIDC queue auth, and Firestore, adding latency to the 99% happy path and blocking zero-database upstream adoption.
- **Fast-path non-blocking `/webhook` + pending-driven `/reconcile` + 5-minute `GET /app/hook/deliveries` redelivery (chosen)**: normal jobs spawn in ~0.8 s; synchronous 4xx quota rejections fail over within 5.5 s; async operation errors are resolved on the next 1-minute `/reconcile` tick only after GCE reports `status == DONE` with an explicit error; missed webhooks are recovered via one App-JWT API call every 5 minutes without scanning all repos every minute.

## Consequences

- `pending.json` stores only operation/job metadata, never plaintext `encoded_jit_config`.
- While an inflight GCE operation remains `PENDING` or `RUNNING`, `/reconcile` waits instead of deleting the JIT registration or double-spawning.
- When all worker pools are exhausted simultaneously, retry latency is up to 1 minute (one Cloud Scheduler tick).
