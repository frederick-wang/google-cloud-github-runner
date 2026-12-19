# Runner Manager Glossary

Shared domain terms for the GCP ephemeral GitHub Actions runner manager.

## Language

**Control Plane**:
The single GCP project running the Cloud Run manager, Secret Manager credentials, Cloud Scheduler triggers, and optional pool config bucket.
_Avoid_: Master project, hub, primary runner host

**Worker Pool**:
A configured target GCP project and list of same-region Compute Engine zones where ephemeral runner VMs are provisioned.
_Avoid_: Backend, node group, account slot

**Standby Pool**:
An enabled worker pool with weight `0` that receives jobs only when all positive-weight pools are exhausted or in cooldown.
_Avoid_: Backup account, fallback tier

**Runner Template**:
A regional Compute Engine instance template whose name prefix matches a workflow job's `gcp-*` or `dependabot` label.
_Avoid_: Machine profile, flavor

**JIT Runner**:
A single-use GitHub Actions self-hosted runner created through `generate-jitconfig` that accepts one job and exits.
_Avoid_: Ephemeral token runner, static runner

**Reconcile Tick**:
A periodic `POST /reconcile` invocation from Cloud Scheduler that checks pending operations, redelivers missed webhooks, and fills unmatched queue deficits.
_Avoid_: Cron sync, poller

**Cooldown**:
A temporary backoff window applied to a worker project or zone after a quota or Spot stockout rejection so burst webhooks spill over immediately.
_Avoid_: Circuit lock, ban

**Dispatch**:
One attempt to provision and run a JIT runner VM for a GitHub Actions job, identified by its runner name.
_Avoid_: Item, event, machine

**Dispatch Record**:
The read-time view of one Dispatch in the admin analytics table, folding its lifecycle events into one row with state, duration, and GitHub job identity.
_Avoid_: Runner event, log line, job row

**Runner Event**:
An append-only lifecycle transition (created, failover, failed, completed) recorded for a Dispatch.
_Avoid_: Audit log, status update
