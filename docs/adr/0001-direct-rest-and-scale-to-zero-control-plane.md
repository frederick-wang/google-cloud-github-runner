---
status: accepted
---

# Direct Compute Engine REST client and scale-to-zero Cloud Run

We replaced `google-cloud-compute` with direct Compute Engine REST v1 calls over `google.auth.transport.requests.AuthorizedSession` and changed Cloud Run defaults to `min_instance_count = 0`, `cpu_idle = true`, and `startup_cpu_boost = true`.

## Context

`google-cloud-compute==1.59.0` imports ~45 MB of generated proto-plus descriptors on module load (~4.5 s on a fast desktop without cached bytecode, and 15-30 s on a single-vCPU Cloud Run container with `startup_cpu_boost = false`). Upstream worked around that cold-start penalty by forcing `min_instance_count >= 1` with CPU always allocated, which bills ~2.6M vCPU-seconds per month (~$70/month per service in Tier 2 regions) even at zero CI load.

## Considered Options

- **Keep `google-cloud-compute` with `min_instance_count = 1` and `cpu_idle = true`**: drops idle cost to ~$14/month per service, but still pays continuously for idle warm instances and carries a 45 MB dependency for five simple REST endpoints.
- **Lazy-import `google-cloud-compute` with `min_instance_count = 0`**: fails on the first cold `/webhook` request because the multi-second import runs inside GitHub's 10-second webhook deadline.
- **Direct GCE REST v1 via `AuthorizedSession` + `min_instance_count = 0` + `cpu_idle = true` + `startup_cpu_boost = true` (chosen)**: removes the heavy protobuf package completely, brings app cold import under 0.3 s, and drops idle Cloud Run cost to $0/month.

## Consequences

- `sourceInstanceTemplate` must be passed as a URL query parameter on `POST .../zones/{zone}/instances` rather than in the JSON body.
- Under `cpu_idle = true`, background Python threads cannot run reliably after an HTTP response finishes; any work beyond a fast bounded webhook must happen on a subsequent request such as `/reconcile`.
