---
status: accepted
---

# Direct GCP REST clients and scale-to-zero Cloud Run

We replaced `google-cloud-compute` and `google-cloud-secret-manager` with direct Compute Engine REST v1 and Secret Manager REST v1 calls over `google.auth.transport.requests.AuthorizedSession`, and changed Cloud Run defaults to `min_instance_count = 0`, `cpu_idle = true`, and `startup_cpu_boost = true`.

## Context

`google-cloud-compute==1.59.0` and `google-cloud-secret-manager` pull in `grpcio` and generated `proto-plus`/`protobuf` descriptors at import time. Even after replacing `google-cloud-compute`, eagerly importing `google.cloud.secretmanager` via `app.services.__init__` still loaded `grpc` and `protobuf` on every cold `/webhook` start. Upstream avoided multi-second cold starts by requiring `min_instance_count >= 1` with CPU always allocated, which bills continuously (~2.6M vCPU-seconds per month, roughly $70/month in Tier 2 regions) even at zero CI load.

## Considered Options

- **Keep `google-cloud-*` SDKs with `min_instance_count = 1` and `cpu_idle = true`**: cuts idle CPU billing, but still pays continuously for idle warm instances and carries `grpcio` + `protobuf` for a small set of simple REST endpoints.
- **Lazy-import `google-cloud-compute` with `min_instance_count = 0`**: fails on the first cold `/webhook` request because the multi-second SDK import runs inside GitHub's 10-second webhook deadline.
- **Direct GCE + Secret Manager REST v1 via `AuthorizedSession` + `min_instance_count = 0` + `cpu_idle = true` + `startup_cpu_boost = true` (chosen)**: removes all `google-cloud-*`, `grpcio`, and `protobuf` packages from runtime `requirements.txt`, keeps app cold import fast without loading `grpc`, and drops idle Cloud Run cost to $0/month.

## Consequences

- `sourceInstanceTemplate` must be passed as a URL query parameter on `POST .../zones/{zone}/instances` rather than in the JSON body.
- Setup and multi-app Secret Manager version writes call `POST https://secretmanager.googleapis.com/v1/projects/{project}/secrets/{secret}:addVersion` over the shared `AuthorizedSession`.
- Under `cpu_idle = true`, background Python threads cannot run reliably after an HTTP response finishes; any work beyond a fast bounded webhook must happen on a subsequent request such as `/reconcile`.
