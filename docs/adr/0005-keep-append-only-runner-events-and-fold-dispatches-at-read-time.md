---
status: accepted
---

# Keep append-only runner events and fold dispatches at read time

Analytics in `/admin` folds append-only `runner_events` documents by runner name into Dispatch Records in `get_summary()` instead of maintaining one mutable Firestore document per Dispatch.

## Context

Each GitHub `workflow_job` webhook independently records a `created`, `failover`, or `completed` Runner Event. Showing those events directly made one runner appear as two table items and required patching completed events from created events. A mutable per-dispatch document would need read-modify-write or `PATCH` update-mask handling for out-of-order and repeated webhooks, migration for legacy auto-ID documents and in-flight runners, and a `created_at` index that tolerates documents created without the field.

## Considered Options

- **One mutable Firestore document per Dispatch**: cleaner read shape, but adds webhook write failure modes, migration work, and missing-field document traps under the free-tier pruning design.
- **Append-only Runner Events folded by runner name at read time (chosen)**: no data migration; existing paired events fold as well; failover attempts remain separate Dispatches; event writes stay independent and non-fatal; the summary query window stays at 200 events to respect free-tier reads. Completed job identity overrides the triggering created event so organization-level runners link to the job that actually ran.

## Consequences

- Legacy events or events older than the query window can lack start time or job identity; duration falls back to GitHub job timestamps for orphan completions and missing values stay empty instead of being given a made-up value.
- Repeated lifecycle events are deduplicated by `(runner key, outcome)` in summary counts and folding.
