"""
Service for processing webhook events and reconciling queued jobs across worker pools.
"""
from collections import Counter, OrderedDict
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import inspect
import logging
import re
import threading
import time
import uuid

from app.clients import GCloudClient, GitHubClient
from app.clients.gcloud_client import GCEApiError, sanitize_label_value
from app.clients.github_client import DELIVERY_CUTOFF_SECONDS, match_runner_label
from app.services.analytics_service import AnalyticsService
from app.services.app_registry import build_github_client, is_multi_app_configured, load_github_apps
from app.services.pool_service import (
    PoolStore,
    get_cooldown_remaining,
    parse_runner_pool_key,
    select_targets,
    set_cooldown,
)
from app.utils.deadline import request_deadline
from app.utils.security import sanitize_github_job_url

logger = logging.getLogger(__name__)

_reconcile_lock = threading.Lock()
_redelivered_ids = {}
_job_claims_lock = threading.Lock()
_job_claims = {}
_last_nonpersistent_sweep_mono = 0.0

WEBHOOK_FAILOVER_BUDGET_SECONDS = 5.5
WAIT_SPAWN_BUDGET_CAP_SECONDS = 75.0
JOB_CLAIM_TTL_SECONDS = 90.0
RECONCILE_LEASE_RENEW_INTERVAL_SECONDS = 60.0
DELIVERY_CHECK_INTERVAL_SECONDS = 300.0
DELIVERY_WATERMARK_OVERLAP_SECONDS = 2.0
REDELIVERY_ATTEMPTS_TTL_SECONDS = 86400.0
MAX_PERSISTED_REDELIVERY_GUIDS = 500
FULL_SWEEP_INTERVAL_SECONDS = 900.0
STALE_PENDING_SECONDS = 1800.0
ANALYTICS_EMIT_TIMEOUT = 1.5
ANALYTICS_EMIT_BUDGET_SECONDS = 2.0
_UNSET = object()


def _supported_kwargs(callable_obj, kwargs):
    """Filter kwargs to those accepted by callable_obj (or its Mock side_effect) without swallowing runtime TypeErrors."""
    target = getattr(callable_obj, "side_effect", None)
    fn = target if callable(target) else callable_obj
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return kwargs
    params = sig.parameters.values()
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
        return kwargs
    accepted = {
        p.name
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    return {k: v for k, v in kwargs.items() if k in accepted}


def _should_wait_for_operation(deadline, nonblocking_spawns=False):
    """Wait synchronously on GCE insert only when non-interactive and >=40s of budget remain."""
    if nonblocking_spawns:
        return False
    if deadline is None:
        return True
    return (deadline - time.monotonic()) >= 40.0


def clear_webhook_caches():
    """Clear process-local webhook dedupe claims, redelivery tracking, and sweep throttle (for tests)."""
    global _last_nonpersistent_sweep_mono
    with _job_claims_lock:
        _job_claims.clear()
    _redelivered_ids.clear()
    _last_nonpersistent_sweep_mono = 0.0


def _op_identity(op):
    """Stable key identifying a tracked GCE create operation."""
    return (
        op.get("project_id") or "",
        op.get("zone") or "",
        op.get("op_name") or "",
    )


def _retry_identity(item):
    """Stable key identifying a tracked queued retry entry."""
    app_key = item.get("app_key") or "default"
    scope_name = item.get("repo") or item.get("org") or ""
    job_id = item.get("job_id")
    if job_id is not None:
        return (app_key, scope_name, job_id)
    return (app_key, scope_name, f"ts:{item.get('created_at')}", item.get("template_name") or "")


def _job_claim_key(app_key, repo_name, org_name, job_id):
    return (app_key or "default", repo_name or org_name or "", job_id)


def _try_acquire_job_claim(claim_key):
    """Atomically claim a job_id in process memory; return (acquired, existing_runner_name)."""
    now = time.monotonic()
    with _job_claims_lock:
        expired = [k for k, (exp, _) in _job_claims.items() if exp <= now]
        for k in expired:
            _job_claims.pop(k, None)
        existing = _job_claims.get(claim_key)
        if existing is not None:
            return False, existing[1]
        _job_claims[claim_key] = (now + JOB_CLAIM_TTL_SECONDS, None)
        return True, None


def _update_job_claim(claim_key, runner_name):
    now = time.monotonic()
    with _job_claims_lock:
        if claim_key in _job_claims:
            _job_claims[claim_key] = (now + JOB_CLAIM_TTL_SECONDS, runner_name)


def _release_job_claim(claim_key):
    with _job_claims_lock:
        _job_claims.pop(claim_key, None)


def _release_job_claim_if_runner(claim_key, runner_name):
    if not runner_name:
        return
    with _job_claims_lock:
        existing = _job_claims.get(claim_key)
        if existing is not None and existing[1] == runner_name:
            _job_claims.pop(claim_key, None)


class WebhookService:
    """Service to process GitHub webhook payloads and trigger runner lifecycle actions."""

    def __init__(self, app_config=None, pool_store=None):
        """Initialize WebhookService with API clients and optional App/Pool configuration."""
        self.app_config = app_config
        self.app_key = app_config.key if app_config is not None else "default"
        self.github_client = build_github_client(app_config) if app_config is not None else GitHubClient()
        self.gcloud_client = GCloudClient()
        self.pool_store = pool_store if pool_store is not None else PoolStore()

    def _validate_payload(self, payload):
        """Validate webhook payload structure and content."""
        if not isinstance(payload, dict):
            raise ValueError("Payload must be a dictionary")

        action = payload.get("action")
        if not action or not isinstance(action, str):
            raise ValueError("Invalid or missing action field")

        workflow_job = payload.get("workflow_job", {})
        if not isinstance(workflow_job, dict):
            raise ValueError("Invalid workflow_job field")

        repository = payload.get("repository", {})
        if not isinstance(repository, dict):
            raise ValueError("Invalid repository field")

        repo_url = repository.get("html_url", "")
        if repo_url and not re.match(r"^https://github\.com/[\w\-\.]+/[\w\-\.]+$", repo_url):
            raise ValueError("Invalid repository URL format")

        return True

    def handle_workflow_job(self, payload, delivery_id=None):
        """Process the workflow_job webhook payload from GitHub."""
        self._validate_payload(payload)

        action = payload.get("action")
        workflow_job = payload.get("workflow_job", {})
        labels = workflow_job.get("labels", [])
        repo_name = payload.get("repository", {}).get("full_name")
        org_name = payload.get("organization", {}).get("login")
        job_id = workflow_job.get("id")
        run_id = workflow_job.get("run_id")
        job_url = sanitize_github_job_url(workflow_job.get("html_url"))

        logger.info(
            "Processing workflow_job action: %s for %s, delivery_id: %s",
            action,
            org_name or repo_name,
            delivery_id,
        )

        if action == "queued":
            template_name = match_runner_label(labels)
            if template_name:
                logger.info(
                    "Found matching label prefix: %s, delivery_id: %s",
                    template_name,
                    delivery_id,
                )
                claim_key = None
                store_claim_scope = repo_name or org_name or "global"
                store_claim_gen = None
                if job_id is not None:
                    claim_key = _job_claim_key(self.app_key, repo_name, org_name, job_id)
                    acquired, existing_runner = _try_acquire_job_claim(claim_key)
                    if not acquired:
                        logger.info(
                            "Skipping duplicate queued webhook for job %s (already claimed: %s), delivery_id: %s",
                            job_id,
                            existing_runner,
                            delivery_id,
                        )
                        return {"action": "deduped", "runner_name": existing_runner}
                    try:
                        existing_inflight = self._find_inflight_runner_for_job(
                            self.app_key, repo_name, org_name, job_id
                        )
                        if existing_inflight:
                            _update_job_claim(claim_key, existing_inflight)
                            logger.info(
                                "Skipping duplicate queued webhook for job %s (inflight runner: %s), delivery_id: %s",
                                job_id,
                                existing_inflight,
                                delivery_id,
                            )
                            return {"action": "deduped", "runner_name": existing_inflight}
                        if self.pool_store.is_persistent:
                            store_ok, store_claim_gen, store_runner = self.pool_store.try_acquire_job_claim(
                                self.app_key,
                                store_claim_scope,
                                job_id,
                                ttl_seconds=JOB_CLAIM_TTL_SECONDS,
                            )
                            if not store_ok:
                                if store_runner:
                                    _update_job_claim(claim_key, store_runner)
                                else:
                                    _release_job_claim(claim_key)
                                logger.info(
                                    "Skipping duplicate queued webhook for job %s (shared claim: %s), delivery_id: %s",
                                    job_id,
                                    store_runner,
                                    delivery_id,
                                )
                                return {"action": "deduped", "runner_name": store_runner}
                    except Exception:
                        _release_job_claim(claim_key)
                        raise
                finalized = [False]

                def _finalize_webhook_spawn(spawned_name):
                    if finalized[0] or not spawned_name:
                        return
                    finalized[0] = True
                    if claim_key is not None:
                        _update_job_claim(claim_key, spawned_name)
                    if store_claim_gen is not None and job_id is not None:
                        self.pool_store.finalize_job_claim(
                            self.app_key,
                            store_claim_scope,
                            job_id,
                            spawned_name,
                            expected_generation=store_claim_gen,
                            ttl_seconds=STALE_PENDING_SECONDS,
                        )

                try:
                    spawn_kwargs = {
                        "delivery_id": delivery_id,
                        "job_id": job_id,
                        "run_id": run_id,
                        "job_url": job_url,
                    }
                    if claim_key is not None or store_claim_gen is not None:
                        spawn_kwargs["on_spawned"] = _finalize_webhook_spawn
                    instance_name = self._handle_queued_job(
                        template_name,
                        repo_name,
                        org_name,
                        **spawn_kwargs,
                    )
                except Exception:
                    if claim_key is not None:
                        _release_job_claim(claim_key)
                    if store_claim_gen is not None and job_id is not None:
                        self.pool_store.release_job_claim(
                            self.app_key, store_claim_scope, job_id, expected_generation=store_claim_gen
                        )
                    raise
                if instance_name is None:
                    if claim_key is not None:
                        _release_job_claim(claim_key)
                    if store_claim_gen is not None and job_id is not None:
                        self.pool_store.release_job_claim(
                            self.app_key, store_claim_scope, job_id, expected_generation=store_claim_gen
                        )
                    if self.pool_store.is_persistent and (org_name or repo_name):
                        return {"action": "queued", "runner_name": None}
                    return {"action": "created", "runner_name": None}
                _finalize_webhook_spawn(instance_name)
                return {"action": "created", "runner_name": instance_name}
            logger.warning(
                "No matching gcp- label prefix found for labels %s. Ignoring job. delivery_id: %s",
                labels,
                delivery_id,
            )
            return {"action": "ignored", "runner_name": None}

        if action == "completed":
            runner_name = self._handle_completed_job(
                workflow_job, delivery_id=delivery_id, repo_name=repo_name
            )
            return {"action": "deleted", "runner_name": runner_name}

        return {"action": "ignored", "runner_name": None}

    @staticmethod
    def _scope_for(org_name, repo_name):
        if org_name:
            return {"org_name": org_name}
        if repo_name:
            return {"repo_name": repo_name}
        return None

    def _safe_delete_jit_runner(self, gh_client, runner_id, scope, delivery_id):
        try:
            gh_client.delete_runner(runner_id, delivery_id=delivery_id, **scope)
        except Exception as cleanup_error:
            logger.error(
                "Failed to delete runner registration %s: %s, delivery_id: %s",
                runner_id,
                cleanup_error,
                delivery_id,
            )

    def _emit_analytics(self, _timeout=ANALYTICS_EMIT_TIMEOUT, **event):
        try:
            if not self.pool_store.is_persistent or not self.pool_store.is_analytics_enabled():
                return
            AnalyticsService().record_event(event, timeout=_timeout)
        except Exception as e:
            logger.warning("Analytics event emission failed: %s", e)

    def _emit_deferred_event(self, event, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.warning("Skipping deferred analytics event after emit budget")
            return
        self._emit_analytics(_timeout=min(ANALYTICS_EMIT_TIMEOUT, remaining), **event)

    def _emit_deferred_analytics(self, events):
        deadline = time.monotonic() + ANALYTICS_EMIT_BUDGET_SECONDS
        for event in events:
            if event.get("outcome") == "created":
                self._emit_deferred_event(event, deadline)
        for event in events:
            if event.get("outcome") != "created":
                self._emit_deferred_event(event, deadline)

    def _record_cooldown_if_capacity_error(self, err, project_id, zone):
        if isinstance(err, GCEApiError):
            if err.is_stockout:
                set_cooldown(project_id, zone=zone, reason="stockout")
            elif err.is_quota_exceeded:
                set_cooldown(project_id, zone=None, reason="quota")

    def _find_inflight_runner_for_job(self, app_key, repo_name, org_name, job_id):
        """Return an existing inflight runner name for (app_key, repo_or_org, job_id), if any."""
        if not self.pool_store.is_persistent or job_id is None:
            return None
        try:
            pending_doc, _ = self.pool_store.load_pending()
        except Exception as e:
            logger.warning("Failed to check pending inflight ops for job %s: %s", job_id, e)
            return None
        now = time.time()
        target_scope = repo_name or org_name or ""
        for op in pending_doc.get("inflight_ops") or []:
            created_at = float(op.get("created_at") or 0.0)
            if created_at and (now - created_at) > STALE_PENDING_SECONDS:
                continue
            op_scope = op.get("repo") or op.get("org") or ""
            if (
                op.get("job_id") == job_id
                and (op.get("app_key") or "default") == (app_key or "default")
                and op_scope == target_scope
            ):
                return op.get("instance_name")
        return None

    def _record_inflight_op(
        self, op_name, pool_key, project_id, zone, instance_name, runner_id,
        template_name, repo_name, org_name, app_key, job_id, run_id=None, job_url=""
    ):
        if not self.pool_store.is_persistent or not op_name:
            return
        entry = {
            "op_name": op_name,
            "pool_key": pool_key,
            "project_id": project_id,
            "zone": zone,
            "instance_name": instance_name,
            "runner_id": runner_id,
            "template_name": template_name,
            "repo": repo_name,
            "org": org_name,
            "app_key": app_key,
            "job_id": job_id,
            "run_id": run_id,
            "job_url": job_url,
            "created_at": time.time(),
        }
        try:
            self.pool_store.mutate_pending(lambda doc: doc["inflight_ops"].append(entry))
        except Exception as e:
            logger.error("pending_write_failure for inflight op %s: %s", op_name, e)

    def _record_queued_retry(
        self, template_name, repo_name, org_name, app_key, job_id, run_id=None, job_url=""
    ):
        if not self.pool_store.is_persistent:
            return
        entry = {
            "template_name": template_name,
            "repo": repo_name,
            "org": org_name,
            "app_key": app_key,
            "job_id": job_id,
            "run_id": run_id,
            "job_url": job_url,
            "created_at": time.time(),
        }
        target_key = _retry_identity(entry)

        def _append_unique(doc):
            if job_id is not None and any(
                _retry_identity(r) == target_key for r in (doc.get("queued_retries") or [])
            ):
                return
            doc["queued_retries"].append(entry)

        try:
            self.pool_store.mutate_pending(_append_unique)
        except Exception as e:
            logger.error("pending_write_failure for queued retry job %s: %s", job_id, e)
            raise

    def _handle_queued_job(
        self,
        template_name,
        repo_name,
        org_name,
        delivery_id=None,
        wait_for_operation=False,
        job_id=None,
        gh_client=None,
        app_key=None,
        run_id=None,
        job_url="",
        record_retry_on_exhaustion=True,
        request_budget_seconds=None,
        on_spawned=None,
    ):
        """Spawn an ephemeral runner VM for a queued workflow job."""
        job_url = sanitize_github_job_url(job_url)
        scope = self._scope_for(org_name, repo_name)
        if scope is None:
            logger.error(
                "Neither repository nor organization found in payload. Ignoring job. delivery_id: %s",
                delivery_id,
            )
            return None

        active_gh = gh_client or self.github_client
        active_app_key = app_key or self.app_key

        if wait_for_operation:
            effective_ctx = (
                nullcontext()
                if request_budget_seconds is None
                else request_deadline(
                    min(WAIT_SPAWN_BUDGET_CAP_SECONDS, max(0.1, float(request_budget_seconds)))
                )
            )
        else:
            budget_limit = (
                WEBHOOK_FAILOVER_BUDGET_SECONDS
                if request_budget_seconds is None
                else min(WEBHOOK_FAILOVER_BUDGET_SECONDS, max(0.1, float(request_budget_seconds)))
            )
            effective_ctx = request_deadline(budget_limit)

        if not self.pool_store.is_persistent:
            with effective_ctx:
                spawned = self._spawn_single_project(
                    template_name,
                    repo_name,
                    scope,
                    active_gh,
                    delivery_id=delivery_id,
                    wait_for_operation=wait_for_operation,
                )
            if spawned and on_spawned is not None:
                on_spawned(spawned)
            return spawned

        pools = self.pool_store.get_pools(include_archived=False)
        targets = select_targets(pools, template_name, include_cooled_down=False)
        if not targets:
            logger.warning(
                "No available worker pool targets for '%s' (all paused or cooled down); queueing retry. delivery_id: %s",
                template_name,
                delivery_id,
            )
            if record_retry_on_exhaustion:
                self._record_queued_retry(
                    template_name,
                    repo_name,
                    org_name,
                    active_app_key,
                    job_id,
                    run_id=run_id,
                    job_url=job_url,
                )
            return None

        analytics_events = []
        created_result = None

        try:
            with effective_ctx as deadline:
                attempted_any = False
                for pool, zone in targets:
                    cooldown_secs, _ = get_cooldown_remaining(pool.project_id, zone)
                    if cooldown_secs > 0:
                        logger.info(
                            "Skipping pool %s (%s/%s) due to active cooldown (%ds), delivery_id: %s",
                            pool.key,
                            pool.project_id,
                            zone,
                            cooldown_secs,
                            delivery_id,
                        )
                        continue
                    if deadline is not None and attempted_any and time.monotonic() >= deadline:
                        logger.warning(
                            "Webhook failover deadline reached for %s, delivery_id: %s",
                            template_name,
                            delivery_id,
                        )
                        break
                    attempted_any = True
                    try:
                        template = self.gcloud_client.find_template(
                            template_name, project_id=pool.project_id, region=pool.region
                        )
                    except TimeoutError:
                        logger.warning(
                            "Webhook failover budget expired during template lookup on %s, delivery_id: %s",
                            pool.key,
                            delivery_id,
                        )
                        break
                    except Exception as e:
                        logger.error(
                            "Template lookup failed on pool %s (%s/%s): %s, delivery_id: %s",
                            pool.key,
                            pool.project_id,
                            pool.region,
                            e,
                            delivery_id,
                        )
                        continue

                    if not template:
                        logger.warning(
                            "No template '%s' in pool %s (%s/%s), skipping. delivery_id: %s",
                            template_name,
                            pool.key,
                            pool.project_id,
                            pool.region,
                            delivery_id,
                        )
                        continue

                    instance_name = self.gcloud_client.new_instance_name(template, pool_key=pool.key)
                    try:
                        jit_config, runner_id = active_gh.generate_jit_config(
                            instance_name, [template_name], delivery_id=delivery_id, **scope
                        )
                    except TimeoutError:
                        logger.warning(
                            "Webhook failover budget expired during JIT generation for %s, delivery_id: %s",
                            template_name,
                            delivery_id,
                        )
                        break

                    attempt_request_id = str(uuid.uuid4())
                    try:
                        created_name = self.gcloud_client.create_runner_instance(
                            jit_config,
                            template,
                            instance_name,
                            repo_name,
                            delivery_id=delivery_id,
                            runner_label=template_name,
                            wait_for_operation=wait_for_operation,
                            project_id=pool.project_id,
                            zone=zone,
                            app_key=active_app_key if is_multi_app_configured() else None,
                            request_id=attempt_request_id,
                        )
                    except Exception as e:
                        self._safe_delete_jit_runner(active_gh, runner_id, scope, delivery_id)
                        self._record_cooldown_if_capacity_error(e, pool.project_id, zone)
                        analytics_events.append(
                            {
                                "pool_key": pool.key,
                                "project_id": pool.project_id,
                                "zone": zone,
                                "template": template_name,
                                "repo": repo_name or "",
                                "app_key": active_app_key,
                                "runner_name": instance_name,
                                "job_id": job_id,
                                "run_id": run_id,
                                "job_url": job_url,
                                "outcome": "failover",
                                "reason": getattr(e, "reason", "") or str(e)[:80],
                            }
                        )
                        logger.warning(
                            "Pool %s (%s/%s) failed for %s: %s; trying next pool. delivery_id: %s",
                            pool.key,
                            pool.project_id,
                            zone,
                            template_name,
                            e,
                            delivery_id,
                        )
                        if isinstance(e, TimeoutError):
                            break
                        continue

                    created_result = (pool, zone, created_name, runner_id)
                    break

            if created_result is not None:
                pool, zone, created_name, runner_id = created_result
                if on_spawned is not None and created_name:
                    on_spawned(created_name)
                op_name = getattr(self.gcloud_client, "last_operation_name", "")
                op_status = getattr(self.gcloud_client, "last_operation_status", "")
                needs_inflight = (not wait_for_operation) or (
                    isinstance(op_status, str) and bool(op_status) and op_status != "DONE"
                )
                if needs_inflight and isinstance(op_name, str) and op_name:
                    self._record_inflight_op(
                        op_name,
                        pool.key,
                        pool.project_id,
                        zone,
                        created_name,
                        runner_id,
                        template_name,
                        repo_name,
                        org_name,
                        active_app_key,
                        job_id,
                        run_id=run_id,
                        job_url=job_url,
                    )
                analytics_events.append(
                    {
                        "pool_key": pool.key,
                        "project_id": pool.project_id,
                        "zone": zone,
                        "template": template_name,
                        "repo": repo_name or "",
                        "app_key": active_app_key,
                        "runner_name": created_name,
                        "job_id": job_id,
                        "run_id": run_id,
                        "job_url": job_url,
                        "outcome": "created",
                    }
                )
                return created_name

            if record_retry_on_exhaustion:
                self._record_queued_retry(
                    template_name,
                    repo_name,
                    org_name,
                    active_app_key,
                    job_id,
                    run_id=run_id,
                    job_url=job_url,
                )
            return None
        finally:
            self._emit_deferred_analytics(analytics_events)

    def _spawn_single_project(
        self, template_name, repo_name, scope, gh_client, delivery_id=None, wait_for_operation=False
    ):
        """Legacy single-project spawn path preserving exact upstream call contracts."""
        try:
            template = self.gcloud_client.find_template(template_name)
            if not template:
                logger.warning(
                    "No matching instance template found for label '%s'. "
                    "Skipping instance creation. delivery_id: %s",
                    template_name,
                    delivery_id,
                )
                return None
            logger.info("Found matching instance template: %s, delivery_id: %s", template.name, delivery_id)

            instance_name = self.gcloud_client.new_instance_name(template)
            jit_config, runner_id = gh_client.generate_jit_config(
                instance_name, [template_name], delivery_id=delivery_id, **scope
            )
            try:
                kwargs = {"delivery_id": delivery_id, "runner_label": template_name}
                if wait_for_operation:
                    kwargs["wait_for_operation"] = True
                return self.gcloud_client.create_runner_instance(
                    jit_config,
                    template,
                    instance_name,
                    repo_name,
                    **kwargs,
                )
            except Exception:
                self._safe_delete_jit_runner(gh_client, runner_id, scope, delivery_id)
                raise
        except Exception as e:
            logger.error("Failed to spawn runner: %s, delivery_id: %s", str(e), delivery_id)
            raise

    def reconcile_queued_jobs(self, force_sweep=False, max_duration_seconds=None, interactive=False):
        """Reconcile inflight operations, queued retries, missed webhooks, and queue deficits."""
        global _last_nonpersistent_sweep_mono
        if not _reconcile_lock.acquire(blocking=False):
            logger.info("Reconcile already running; skipping this tick")
            return []
        deadline = (
            time.monotonic() + float(max_duration_seconds)
            if max_duration_seconds is not None
            else None
        )
        lease_owner = uuid.uuid4().hex
        lease_acquired = False
        lease_state = {"gen": None, "last_renew_mono": 0.0, "lost": False}
        try:
            if not self.pool_store.is_persistent:
                now_mono = time.monotonic()
                if (
                    not force_sweep
                    and _last_nonpersistent_sweep_mono > 0.0
                    and (now_mono - _last_nonpersistent_sweep_mono) < FULL_SWEEP_INTERVAL_SECONDS
                ):
                    return []
                created, clean = self._sweep_single_app_with_status(
                    self.github_client,
                    app_key=self.app_key,
                    deadline=deadline,
                    nonblocking_spawns=interactive,
                )
                if clean:
                    _last_nonpersistent_sweep_mono = time.monotonic()
                return created

            lease_acquired, lease_gen = self.pool_store.try_acquire_reconcile_lease(lease_owner)
            if not lease_acquired:
                logger.info("Reconcile lease currently held by another instance; skipping this tick")
                return []
            lease_state["gen"] = lease_gen
            lease_state["last_renew_mono"] = time.monotonic()

            def ensure_lease():
                if lease_state["lost"]:
                    return False
                now_mono = time.monotonic()
                if (now_mono - lease_state["last_renew_mono"]) < RECONCILE_LEASE_RENEW_INTERVAL_SECONDS:
                    return True
                try:
                    ok, new_gen = self.pool_store.renew_reconcile_lease(
                        lease_owner, expected_generation=lease_state["gen"]
                    )
                except Exception as e:
                    logger.warning("Reconcile lease renewal failed (owner=%s): %s", lease_owner, e)
                    lease_state["lost"] = True
                    return False
                if not ok:
                    logger.warning(
                        "Reconcile lease lost during renewal (owner=%s); aborting remaining work",
                        lease_owner,
                    )
                    lease_state["lost"] = True
                    return False
                lease_state["gen"] = new_gen
                lease_state["last_renew_mono"] = time.monotonic()
                return True

            created = []
            now = time.time()
            if is_multi_app_configured():
                ready_apps = [cfg for cfg in load_github_apps() if cfg.is_ready]
                if not ready_apps:
                    logger.info("No ready GitHub Apps (with installation_id) configured; skipping reconcile")
                    return []
                gh_clients = {cfg.key: build_github_client(cfg) for cfg in ready_apps}
            else:
                all_apps = load_github_apps()
                gh_clients = {cfg.key: build_github_client(cfg) for cfg in all_apps}
            default_gh = gh_clients.get(self.app_key) or next(iter(gh_clients.values()))

            created.extend(
                self._process_pending_state(
                    gh_clients,
                    default_gh,
                    now,
                    deadline=deadline,
                    ensure_lease=ensure_lease,
                    nonblocking_spawns=interactive,
                )
            )
            if not ensure_lease():
                return created

            pending_doc, _ = self.pool_store.load_pending()
            legacy_delivery_ts = float(pending_doc.get("last_delivery_check_ts") or 0.0)
            delivery_watermarks = dict(pending_doc.get("delivery_watermarks") or {})
            persisted_redelivery_attempts = dict(pending_doc.get("redelivery_attempts") or {})
            fallback_delivery_ts = 0.0 if delivery_watermarks else legacy_delivery_ts
            legacy_last_sweep_ts = float(pending_doc.get("last_full_sweep_ts") or 0.0)
            sweep_by_app = dict(pending_doc.get("last_full_sweep_by_app") or {})

            updated_delivery_watermarks = {}
            truncated_delivery_cutoffs = {}
            updated_guid_attempts = {}

            def check_budget_and_lease():
                return (deadline is None or time.monotonic() < deadline) and ensure_lease()

            if (deadline is None or time.monotonic() < deadline) and ensure_lease():
                for app_key, gh_client in gh_clients.items():
                    app_wm = float(delivery_watermarks.get(app_key, fallback_delivery_ts) or 0.0)
                    if (now - app_wm) < DELIVERY_CHECK_INTERVAL_SECONDS:
                        continue
                    if not ensure_lease():
                        break
                    if deadline is not None and time.monotonic() >= deadline:
                        logger.warning("Reconcile duration budget reached; deferring remaining delivery checks")
                        break
                    since = (
                        max(0.0, app_wm - DELIVERY_WATERMARK_OVERLAP_SECONDS)
                        if app_wm > 0.0
                        else (now - DELIVERY_CHECK_INTERVAL_SECONDS)
                    )
                    raw_app_attempts = persisted_redelivery_attempts.get(app_key)
                    app_guid_counts = {}
                    if isinstance(raw_app_attempts, dict):
                        for g_key, entry in raw_app_attempts.items():
                            if isinstance(entry, dict):
                                ts = float(entry.get("ts") or 0.0)
                                if ts and (now - ts) > REDELIVERY_ATTEMPTS_TTL_SECONDS:
                                    continue
                                app_guid_counts[str(g_key)] = int(entry.get("count") or 0)
                            elif isinstance(entry, int):
                                app_guid_counts[str(g_key)] = entry
                    before_counts = dict(app_guid_counts)
                    try:
                        app_attempted = _redelivered_ids.setdefault(app_key, OrderedDict())
                        delivery_ctx = (
                            request_deadline(max(0.1, deadline - time.monotonic()))
                            if deadline is not None
                            else nullcontext()
                        )
                        with delivery_ctx:
                            delivery_kwargs = _supported_kwargs(
                                gh_client.redeliver_failed_webhooks,
                                {
                                    "guid_attempts": app_guid_counts,
                                    "should_continue": check_budget_and_lease,
                                },
                            )
                            redelivered = gh_client.redeliver_failed_webhooks(
                                since, app_attempted, **delivery_kwargs
                            )
                        if redelivered:
                            logger.info("Reconcile redelivered %d webhook(s) for app %s", len(redelivered), app_key)
                        raw_cutoff = getattr(gh_client, "last_delivery_cutoff", _UNSET)
                        if isinstance(raw_cutoff, (int, float)) and not isinstance(raw_cutoff, bool):
                            updated_delivery_watermarks[app_key] = float(raw_cutoff)
                        elif raw_cutoff is None:
                            if getattr(gh_client, "last_delivery_aborted", False) is True:
                                logger.warning(
                                    "Aborted webhook delivery scan for app %s due to reconcile budget or lease loss; "
                                    "holding delivery watermark",
                                    app_key,
                                )
                            else:
                                logger.warning(
                                    "Holding webhook delivery watermark for app %s due to truncated delivery scan; "
                                    "forcing full sweep",
                                    app_key,
                                )
                                post_cutoff = getattr(gh_client, "last_delivery_post_sweep_cutoff", None)
                                truncated_delivery_cutoffs[app_key] = (
                                    float(post_cutoff)
                                    if isinstance(post_cutoff, (int, float)) and not isinstance(post_cutoff, bool)
                                    else (now - DELIVERY_CUTOFF_SECONDS)
                                )
                        else:
                            updated_delivery_watermarks[app_key] = now - DELIVERY_CUTOFF_SECONDS
                    except Exception as e:
                        logger.warning("Reconcile webhook delivery check failed for app %s: %s", app_key, e)
                    finally:
                        changed = {
                            g: cnt for g, cnt in app_guid_counts.items() if cnt > before_counts.get(g, 0)
                        }
                        if changed:
                            updated_guid_attempts[app_key] = changed

            if updated_delivery_watermarks or updated_guid_attempts:
                all_app_keys = set(gh_clients.keys())

                def _record_delivery_watermarks(doc):
                    per_app = dict(doc.get("delivery_watermarks") or {})
                    legacy_ts = float(doc.get("last_delivery_check_ts") or 0.0)
                    if not per_app and legacy_ts > 0.0:
                        for ak in all_app_keys:
                            per_app[ak] = legacy_ts
                    for ak, wm in updated_delivery_watermarks.items():
                        per_app[ak] = max(float(per_app.get(ak) or 0.0), float(wm))
                    doc["delivery_watermarks"] = per_app
                    if all_app_keys and all(ak in per_app for ak in all_app_keys):
                        doc["last_delivery_check_ts"] = min(float(per_app[ak] or 0.0) for ak in all_app_keys)

                    if updated_guid_attempts:
                        attempts_by_app = dict(doc.get("redelivery_attempts") or {})
                        for ak, changed in updated_guid_attempts.items():
                            existing = dict(attempts_by_app.get(ak) or {})
                            pruned = {}
                            for g_key, entry in existing.items():
                                if isinstance(entry, dict):
                                    ts = float(entry.get("ts") or 0.0)
                                    if ts and (now - ts) > REDELIVERY_ATTEMPTS_TTL_SECONDS:
                                        continue
                                    pruned[str(g_key)] = {"count": int(entry.get("count") or 0), "ts": ts or now}
                                elif isinstance(entry, int):
                                    pruned[str(g_key)] = {"count": entry, "ts": now}
                            for g_key, cnt in changed.items():
                                prev_cnt = pruned.get(g_key, {}).get("count", 0)
                                pruned[g_key] = {"count": max(prev_cnt, int(cnt)), "ts": now}
                            if len(pruned) > MAX_PERSISTED_REDELIVERY_GUIDS:
                                newest = sorted(
                                    pruned.items(),
                                    key=lambda item: float(item[1].get("ts") or 0.0),
                                    reverse=True,
                                )[:MAX_PERSISTED_REDELIVERY_GUIDS]
                                pruned = dict(newest)
                            attempts_by_app[ak] = pruned
                        doc["redelivery_attempts"] = attempts_by_app

                self.pool_store.mutate_pending(_record_delivery_watermarks)

            swept_apps_clean = []
            fallback_sweep_ts = 0.0 if sweep_by_app else legacy_last_sweep_ts
            if (deadline is None or time.monotonic() < deadline) and ensure_lease():
                for app_key, gh_client in gh_clients.items():
                    app_last_sweep = float(sweep_by_app.get(app_key, fallback_sweep_ts) or 0.0)
                    if (
                        not force_sweep
                        and app_key not in truncated_delivery_cutoffs
                        and (now - app_last_sweep) < FULL_SWEEP_INTERVAL_SECONDS
                    ):
                        continue
                    if not ensure_lease():
                        break
                    if deadline is not None and time.monotonic() >= deadline:
                        logger.warning("Reconcile duration budget reached; deferring remaining sweeps")
                        break
                    try:
                        app_created, clean = self._sweep_single_app_with_status(
                            gh_client,
                            app_key=app_key,
                            deadline=deadline,
                            ensure_lease=ensure_lease,
                            nonblocking_spawns=interactive,
                        )
                        created.extend(app_created)
                        if clean:
                            swept_apps_clean.append(app_key)
                    except Exception as e:
                        logger.error("Reconcile full sweep failed for app %s: %s", app_key, e)

            if swept_apps_clean:
                all_app_keys = set(gh_clients.keys())
                post_sweep_watermarks = {
                    ak: truncated_delivery_cutoffs[ak]
                    for ak in swept_apps_clean
                    if ak in truncated_delivery_cutoffs
                }

                def _record_clean_sweeps(doc):
                    per_app = dict(doc.get("last_full_sweep_by_app") or {})
                    for ak in swept_apps_clean:
                        per_app[ak] = max(float(per_app.get(ak) or 0.0), now)
                    doc["last_full_sweep_by_app"] = per_app
                    if all_app_keys and all(
                        (now - float(per_app.get(ak, 0.0) or 0.0)) < FULL_SWEEP_INTERVAL_SECONDS
                        for ak in all_app_keys
                    ):
                        doc["last_full_sweep_ts"] = max(float(doc.get("last_full_sweep_ts") or 0.0), now)
                    if post_sweep_watermarks:
                        wm_map = dict(doc.get("delivery_watermarks") or {})
                        legacy_ts = float(doc.get("last_delivery_check_ts") or 0.0)
                        if not wm_map and legacy_ts > 0.0:
                            for ak in all_app_keys:
                                wm_map[ak] = legacy_ts
                        for ak, wm in post_sweep_watermarks.items():
                            wm_map[ak] = max(float(wm_map.get(ak) or 0.0), float(wm))
                        doc["delivery_watermarks"] = wm_map
                        if all_app_keys and all(ak in wm_map for ak in all_app_keys):
                            doc["last_delivery_check_ts"] = min(float(wm_map[ak] or 0.0) for ak in all_app_keys)

                self.pool_store.mutate_pending(_record_clean_sweeps)

            return created
        finally:
            if lease_acquired and not lease_state["lost"]:
                self.pool_store.release_reconcile_lease(lease_owner, expected_generation=lease_state["gen"])
            _reconcile_lock.release()
            try:
                if (
                    lease_acquired
                    and not lease_state["lost"]
                    and not interactive
                    and (deadline is None or time.monotonic() < deadline)
                    and self.pool_store.is_persistent
                    and self.pool_store.is_analytics_enabled()
                ):
                    AnalyticsService().maybe_prune()
            except Exception as e:
                logger.warning("Analytics prune failed: %s", e)

    def _process_pending_state(
        self, gh_clients, default_gh, now, deadline=None, ensure_lease=None, nonblocking_spawns=False
    ):
        """Check inflight GCE operations and retry queued jobs from pending.json."""
        pending_doc, _ = self.pool_store.load_pending()
        inflight = list(pending_doc.get("inflight_ops") or [])
        retries = list(pending_doc.get("queued_retries") or [])
        if not inflight and not retries:
            return []

        resolved_op_keys = set()
        new_retries = []
        for op in inflight:
            if ensure_lease is not None and not ensure_lease():
                break
            if deadline is not None and time.monotonic() >= deadline:
                logger.warning("Reconcile duration budget reached while checking inflight ops")
                break
            op_key = _op_identity(op)
            created_at = float(op.get("created_at") or 0.0)
            if created_at and (now - created_at) > STALE_PENDING_SECONDS:
                resolved_op_keys.add(op_key)
                continue
            try:
                status_info = self.gcloud_client.get_zone_operation(
                    op["op_name"], project_id=op["project_id"], zone=op["zone"]
                )
            except GCEApiError as e:
                if e.is_not_found:
                    resolved_op_keys.add(op_key)
                    continue
                continue
            except Exception as e:
                logger.warning("Failed to inspect inflight op %s: %s", op.get("op_name"), e)
                continue

            if status_info["status"] != "DONE":
                # Keep waiting while GCE operation is still PENDING/RUNNING; never delete JIT or double-spawn.
                continue

            resolved_op_keys.add(op_key)
            if status_info["error"] is None:
                continue

            # Definitively failed asynchronously on GCE: release failed claim, apply cooldown, clean up JIT, and re-queue.
            if op.get("job_id") is not None:
                op_app_key = op.get("app_key") or "default"
                op_scope = op.get("repo") or op.get("org") or "global"
                _release_job_claim_if_runner(
                    _job_claim_key(op_app_key, op.get("repo"), op.get("org"), op["job_id"]),
                    op.get("instance_name"),
                )
                if self.pool_store.is_persistent:
                    self.pool_store.release_job_claim(
                        op_app_key,
                        op_scope,
                        op["job_id"],
                        expected_runner_name=op.get("instance_name"),
                    )
            self._record_cooldown_if_capacity_error(status_info["error"], op["project_id"], op["zone"])
            op_error = status_info["error"]
            self._emit_analytics(
                pool_key=op.get("pool_key"),
                project_id=op.get("project_id"),
                zone=op.get("zone"),
                template=op.get("template_name", ""),
                repo=op.get("repo") or "",
                app_key=op.get("app_key") or self.app_key,
                runner_name=op.get("instance_name"),
                job_id=op.get("job_id"),
                run_id=op.get("run_id"),
                job_url=sanitize_github_job_url(op.get("job_url", "")),
                outcome="failover",
                reason=getattr(op_error, "reason", "") or str(op_error)[:80],
            )
            entry_app_key = op.get("app_key")
            gh_client = gh_clients.get(entry_app_key) if entry_app_key else default_gh
            if gh_client is None:
                logger.warning("Skipping failed op cleanup for unknown app_key %r", entry_app_key)
                continue
            scope = self._scope_for(op.get("org"), op.get("repo"))
            if scope and op.get("runner_id") is not None:
                self._safe_delete_jit_runner(gh_client, op["runner_id"], scope, "reconcile-op")

            still_queued = True
            if op.get("repo") and op.get("job_id") is not None:
                try:
                    still_queued = gh_client.get_job_status(op["repo"], op["job_id"]) == "queued"
                except Exception as e:
                    logger.warning("Failed to check job %s status: %s", op.get("job_id"), e)
            if still_queued:
                new_retries.append(
                    {
                        "template_name": op["template_name"],
                        "repo": op.get("repo"),
                        "org": op.get("org"),
                        "app_key": op.get("app_key", "default"),
                        "job_id": op.get("job_id"),
                        "run_id": op.get("run_id"),
                        "job_url": op.get("job_url", ""),
                        "created_at": op.get("created_at", now),
                    }
                )

        resolved_retry_keys = set()
        added_retries = []
        created = []

        def _process_retry_item(item):
            created_at = float(item.get("created_at") or 0.0)
            if created_at and (now - created_at) > STALE_PENDING_SECONDS:
                return True, None
            entry_app_key = item.get("app_key")
            gh_client = gh_clients.get(entry_app_key) if entry_app_key else default_gh
            if gh_client is None:
                logger.warning("Dropping queued retry for unknown app_key %r", entry_app_key)
                return True, None
            if item.get("repo") and item.get("job_id") is not None:
                try:
                    status = gh_client.get_job_status(item["repo"], item["job_id"])
                    if status != "queued":
                        return True, None
                except Exception as e:
                    logger.warning("Reconcile job status check failed for %s: %s", item.get("job_id"), e)
                    return False, None

            item_job_id = item.get("job_id")
            item_app_key = item.get("app_key") or "default"
            item_scope = item.get("repo") or item.get("org") or "global"
            claim_gen = None
            if self.pool_store.is_persistent and item_job_id is not None:
                try:
                    claim_ok, claim_gen, claim_runner = self.pool_store.try_acquire_job_claim(
                        item_app_key, item_scope, item_job_id, ttl_seconds=JOB_CLAIM_TTL_SECONDS
                    )
                except Exception as e:
                    logger.warning("Reconcile job claim check failed for %s: %s", item_job_id, e)
                    return False, None
                if not claim_ok:
                    logger.info(
                        "Reconcile retry skipping job %s (already claimed/spawned: %s)",
                        item_job_id,
                        claim_runner,
                    )
                    return bool(claim_runner), None

            finalized_retry = [False]

            def _finalize_retry_spawn(spawned_name):
                if finalized_retry[0] or not spawned_name:
                    return
                finalized_retry[0] = True
                if claim_gen is not None and item_job_id is not None:
                    self.pool_store.finalize_job_claim(
                        item_app_key,
                        item_scope,
                        item_job_id,
                        spawned_name,
                        expected_generation=claim_gen,
                        ttl_seconds=STALE_PENDING_SECONDS,
                    )

            try:
                call_kwargs = {
                    "delivery_id": "reconcile-retry",
                    "wait_for_operation": _should_wait_for_operation(deadline, nonblocking_spawns=nonblocking_spawns),
                    "job_id": item_job_id,
                    "run_id": item.get("run_id"),
                    "job_url": item.get("job_url", ""),
                    "gh_client": gh_client,
                    "app_key": item_app_key,
                    "record_retry_on_exhaustion": False,
                }
                if claim_gen is not None and item_job_id is not None:
                    call_kwargs["on_spawned"] = _finalize_retry_spawn
                if deadline is not None:
                    call_kwargs["request_budget_seconds"] = max(0.1, deadline - time.monotonic())
                name = self._handle_queued_job(
                    item["template_name"],
                    item.get("repo"),
                    item.get("org"),
                    **call_kwargs,
                )
                if name:
                    _finalize_retry_spawn(name)
                    return True, name
                if claim_gen is not None and item_job_id is not None:
                    self.pool_store.release_job_claim(
                        item_app_key, item_scope, item_job_id, expected_generation=claim_gen
                    )
                return False, None
            except Exception as e:
                if claim_gen is not None and item_job_id is not None:
                    self.pool_store.release_job_claim(
                        item_app_key, item_scope, item_job_id, expected_generation=claim_gen
                    )
                logger.error("Reconcile retry failed for %s: %s", item.get("repo"), e)
                return False, None

        for item in retries:
            if ensure_lease is not None and not ensure_lease():
                break
            if deadline is not None and time.monotonic() >= deadline:
                logger.warning("Reconcile duration budget reached while retrying queued jobs")
                break
            done, spawned = _process_retry_item(item)
            if spawned:
                created.append(spawned)
            if done:
                resolved_retry_keys.add(_retry_identity(item))

        for idx, item in enumerate(new_retries):
            if (ensure_lease is not None and not ensure_lease()) or (
                deadline is not None and time.monotonic() >= deadline
            ):
                added_retries.extend(new_retries[idx:])
                break
            done, spawned = _process_retry_item(item)
            if spawned:
                created.append(spawned)
            elif not done:
                added_retries.append(item)

        if resolved_op_keys or resolved_retry_keys or added_retries:
            def _merge_pending(doc):
                doc["inflight_ops"] = [
                    op for op in (doc.get("inflight_ops") or [])
                    if _op_identity(op) not in resolved_op_keys
                ]
                kept_retries = [
                    r for r in (doc.get("queued_retries") or [])
                    if _retry_identity(r) not in resolved_retry_keys
                ]
                existing_keys = {
                    _retry_identity(r) for r in kept_retries if r.get("job_id") is not None
                }
                for item in added_retries:
                    key = _retry_identity(item)
                    if item.get("job_id") is not None and key in existing_keys:
                        continue
                    kept_retries.append(item)
                    if item.get("job_id") is not None:
                        existing_keys.add(key)
                doc["queued_retries"] = kept_retries

            self.pool_store.mutate_pending(_merge_pending)
        return created

    def _sweep_single_app(self, gh_client, app_key="default", deadline=None):
        """Run full queued-job deficit sweep for one GitHub App installation."""
        created, _ = self._sweep_single_app_with_status(gh_client, app_key=app_key, deadline=deadline)
        return created

    def _sweep_single_app_with_status(
        self, gh_client, app_key="default", deadline=None, ensure_lease=None, nonblocking_spawns=False
    ):
        """Run full queued-job deficit sweep and return (created_names, completed_cleanly)."""
        if ensure_lease is not None and not ensure_lease():
            return [], False
        if deadline is not None and time.monotonic() >= deadline:
            return [], False

        def check_sweep_continue():
            return (deadline is None or time.monotonic() < deadline) and (
                ensure_lease is None or ensure_lease()
            )

        snapshot_ctx = (
            request_deadline(max(0.1, deadline - time.monotonic()))
            if deadline is not None
            else nullcontext()
        )
        with snapshot_ctx:
            snapshot = self._get_jobs_snapshot(gh_client, should_continue=check_sweep_continue)
        jobs = snapshot["queued"]
        raw_in_progress = snapshot["in_progress_counts"]
        had_snapshot_error = bool(snapshot.get("had_errors", False))
        in_progress_counts = Counter()
        for tpl_key, count in raw_in_progress.items():
            in_progress_counts[sanitize_label_value(tpl_key)] += count

        cutoff = datetime.now(timezone.utc) - timedelta(seconds=30)
        by_template = {}
        for job in jobs:
            created_at = job.get("created_at")
            if created_at and datetime.fromisoformat(created_at.replace("Z", "+00:00")) > cutoff:
                continue
            raw_template = job.get("template") or match_runner_label(job.get("labels", []))
            if raw_template:
                norm_template = sanitize_label_value(raw_template)
                by_template.setdefault(norm_template, []).append((raw_template, job))
        if not by_template:
            return [], (not had_snapshot_error)

        if ensure_lease is not None and not ensure_lease():
            return [], False
        if deadline is not None and time.monotonic() >= deadline:
            return [], False
        booting_counts, running_counts, visible_names, had_list_error = self._get_vm_status_counts_detailed(
            app_key=app_key
        )
        if had_list_error:
            logger.warning(
                "Reconcile sweep aborted for app %s due to partial GCE VM listing error (fail closed)",
                app_key,
            )
            return [], False

        counted_runner_names = set(visible_names)
        if self.pool_store.is_persistent:
            try:
                pending_doc, _ = self.pool_store.load_pending()
            except Exception as e:
                logger.warning(
                    "Reconcile sweep aborted for app %s because pending.json could not be read: %s",
                    app_key,
                    e,
                )
                return [], False
            now_ts = time.time()
            for op in pending_doc.get("inflight_ops") or []:
                op_created = float(op.get("created_at") or 0.0)
                if op_created and (now_ts - op_created) > STALE_PENDING_SECONDS:
                    continue
                op_app = op.get("app_key")
                if op_app and app_key and op_app != app_key:
                    continue
                inst_name = op.get("instance_name")
                if inst_name and inst_name in visible_names:
                    continue
                if inst_name:
                    counted_runner_names.add(inst_name)
                op_tpl = op.get("template_name")
                if op_tpl:
                    booting_counts[sanitize_label_value(op_tpl)] += 1

        created = []
        had_spawn_error = False
        for norm_template, template_entries in by_template.items():
            unmatched_vms = booting_counts.get(norm_template, 0) + max(
                0, running_counts.get(norm_template, 0) - in_progress_counts.get(norm_template, 0)
            )
            remaining_deficit = len(template_entries) - unmatched_vms
            if remaining_deficit <= 0:
                continue
            for raw_template, job in template_entries:
                if remaining_deficit <= 0:
                    break
                if ensure_lease is not None and not ensure_lease():
                    return created, False
                if deadline is not None and time.monotonic() >= deadline:
                    logger.warning("Reconcile sweep duration budget reached for app %s", app_key)
                    return created, False
                job_id = job.get("job_id")
                job_scope = job.get("repo") or job.get("org") or "global"
                claim_gen = None
                if self.pool_store.is_persistent and job_id is not None:
                    try:
                        claim_ok, claim_gen, claim_runner = self.pool_store.try_acquire_job_claim(
                            app_key, job_scope, job_id, ttl_seconds=JOB_CLAIM_TTL_SECONDS
                        )
                    except Exception as e:
                        had_spawn_error = True
                        logger.warning("Reconcile sweep job claim check failed for %s: %s", job_id, e)
                        continue
                    if not claim_ok:
                        if not claim_runner or claim_runner not in counted_runner_names:
                            remaining_deficit -= 1
                        logger.info(
                            "Reconcile sweep skipping job %s (already claimed/spawned: %s)",
                            job_id,
                            claim_runner,
                        )
                        continue
                remaining_deficit -= 1
                finalized_sweep = [False]

                def _finalize_sweep_spawn(spawned_name):
                    if finalized_sweep[0] or not spawned_name:
                        return
                    finalized_sweep[0] = True
                    if claim_gen is not None and job_id is not None:
                        self.pool_store.finalize_job_claim(
                            app_key,
                            job_scope,
                            job_id,
                            spawned_name,
                            expected_generation=claim_gen,
                            ttl_seconds=STALE_PENDING_SECONDS,
                        )

                try:
                    wait_op = _should_wait_for_operation(deadline, nonblocking_spawns=nonblocking_spawns)
                    if self.pool_store.is_persistent:
                        call_kwargs = {
                            "delivery_id": "reconcile",
                            "wait_for_operation": wait_op,
                            "job_id": job_id,
                            "run_id": job.get("run_id"),
                            "job_url": job.get("job_url", ""),
                            "gh_client": gh_client,
                            "app_key": app_key,
                        }
                        if claim_gen is not None and job_id is not None:
                            call_kwargs["on_spawned"] = _finalize_sweep_spawn
                        if deadline is not None:
                            call_kwargs["request_budget_seconds"] = max(0.1, deadline - time.monotonic())
                        name = self._handle_queued_job(
                            raw_template,
                            job["repo"],
                            job.get("org"),
                            **call_kwargs,
                        )
                    else:
                        call_kwargs = {
                            "delivery_id": "reconcile",
                            "wait_for_operation": wait_op,
                        }
                        if deadline is not None:
                            call_kwargs["request_budget_seconds"] = max(0.1, deadline - time.monotonic())
                        name = self._handle_queued_job(
                            raw_template,
                            job["repo"],
                            job.get("org"),
                            **call_kwargs,
                        )
                    if name:
                        _finalize_sweep_spawn(name)
                        created.append(name)
                    elif claim_gen is not None and job_id is not None:
                        self.pool_store.release_job_claim(
                            app_key, job_scope, job_id, expected_generation=claim_gen
                        )
                except Exception as e:
                    if claim_gen is not None and job_id is not None:
                        self.pool_store.release_job_claim(
                            app_key, job_scope, job_id, expected_generation=claim_gen
                        )
                    had_spawn_error = True
                    logger.error("Reconcile: failed to create runner for %s: %s", job["repo"], e)
        return created, (not had_spawn_error and not had_snapshot_error)

    def _get_jobs_snapshot(self, gh_client=None, should_continue=None):
        """Read queued jobs, in-progress counts, and error status (compatible with legacy mocks)."""
        active_gh = gh_client or self.github_client
        snap_kwargs = (
            _supported_kwargs(active_gh.list_runner_jobs_snapshot, {"should_continue": should_continue})
            if should_continue is not None
            else {}
        )
        snapshot = active_gh.list_runner_jobs_snapshot(**snap_kwargs)
        if isinstance(snapshot, dict) and "queued" in snapshot:
            return {
                "queued": snapshot["queued"],
                "in_progress_counts": snapshot.get("in_progress_counts") or Counter(),
                "had_errors": bool(snapshot.get("had_errors", False)),
            }
        return {
            "queued": active_gh.list_queued_gcp_jobs(),
            "in_progress_counts": Counter(),
            "had_errors": False,
        }

    def _normalize_count_map(self, counts):
        normalized = Counter()
        for key, value in (counts or {}).items():
            normalized[sanitize_label_value(key)] += value
        return normalized

    def _get_vm_status_counts_detailed(self, app_key=None):
        """Return (booting_counts, running_counts, visible_names, had_error) across worker pools."""
        if not self.pool_store.is_persistent:
            snap = self.gcloud_client.list_runner_status_snapshot()
            if isinstance(snap, dict) and "booting" in snap and "running" in snap:
                return (
                    self._normalize_count_map(snap["booting"]),
                    self._normalize_count_map(snap["running"]),
                    set(snap.get("names") or ()),
                    False,
                )
            status_counts = self.gcloud_client.list_runner_status_counts()
            if isinstance(status_counts, tuple) and len(status_counts) == 2:
                return (
                    self._normalize_count_map(status_counts[0]),
                    self._normalize_count_map(status_counts[1]),
                    set(),
                    False,
                )
            return (
                self._normalize_count_map(self.gcloud_client.list_runner_template_counts()),
                Counter(),
                set(),
                False,
            )

        total_booting = Counter()
        total_running = Counter()
        visible_names = set()
        had_error = False
        filter_app = app_key if is_multi_app_configured() else None
        targets_enabled = {}
        target_pool_keys = {}
        for pool in self.pool_store.get_pools(include_archived=False):
            for zone in pool.zones:
                pair = (pool.project_id, zone)
                targets_enabled[pair] = targets_enabled.get(pair, False) or bool(pool.enabled)
                target_pool_keys.setdefault(pair, pool.key)

        for (proj_id, zone), is_enabled in targets_enabled.items():
            try:
                snap = self.gcloud_client.list_runner_status_snapshot(
                    project_id=proj_id, zone=zone, app_key=filter_app
                )
                if isinstance(snap, dict) and "booting" in snap and "running" in snap:
                    total_booting.update(self._normalize_count_map(snap["booting"]))
                    total_running.update(self._normalize_count_map(snap["running"]))
                    visible_names.update(snap.get("names") or ())
                else:
                    booting, running = self.gcloud_client.list_runner_status_counts(
                        project_id=proj_id, zone=zone, app_key=filter_app
                    )
                    total_booting.update(self._normalize_count_map(booting))
                    total_running.update(self._normalize_count_map(running))
            except Exception as e:
                if is_enabled:
                    had_error = True
                logger.warning(
                    "Reconcile failed to count VMs in pool %s (%s/%s, enabled=%s): %s",
                    target_pool_keys.get((proj_id, zone), "?"),
                    proj_id,
                    zone,
                    is_enabled,
                    e,
                )
        return total_booting, total_running, visible_names, had_error

    def _get_vm_status_counts(self, app_key=None):
        """Aggregate (booting, running) VM counts across configured worker pools."""
        booting, running, _, _ = self._get_vm_status_counts_detailed(app_key=app_key)
        return booting, running

    def _handle_completed_job(self, workflow_job, delivery_id=None, repo_name=None):
        """Delete the ephemeral GCE VM for a completed workflow job."""
        runner_name = workflow_job.get("runner_name")
        template_name = match_runner_label(workflow_job.get("labels") or []) or ""
        effective_repo = repo_name or ""
        job_id = workflow_job.get("id")
        run_id = workflow_job.get("run_id")
        job_url = sanitize_github_job_url(workflow_job.get("html_url"))
        job_started_at = workflow_job.get("started_at") if isinstance(workflow_job.get("started_at"), str) else ""
        job_completed_at = workflow_job.get("completed_at") if isinstance(workflow_job.get("completed_at"), str) else ""
        logger.info("Job completed. Cleaning up runner: %s, delivery_id: %s", runner_name, delivery_id)

        if not runner_name:
            logger.warning("Job completed but no runner_name found in payload. delivery_id: %s", delivery_id)
            return None

        if not runner_name.startswith("gcp-runner-"):
            logger.warning("gcp-runner prefix not found in runner name %s. Ignoring job.", runner_name)
            return None

        if not self.pool_store.is_persistent:
            try:
                self.gcloud_client.delete_runner_instance(runner_name, delivery_id=delivery_id)
                return runner_name
            except Exception as e:
                logger.error("Failed to delete runner %s: %s, delivery_id: %s", runner_name, str(e), delivery_id)
                raise

        pool_key = parse_runner_pool_key(runner_name)
        if pool_key:
            pool = self.pool_store.get_pool(pool_key)
            if pool:
                last_error = None
                for zone in pool.zones:
                    try:
                        deleted = self.gcloud_client.delete_runner_instance(
                            runner_name,
                            delivery_id=delivery_id,
                            project_id=pool.project_id,
                            zone=zone,
                            ignore_not_found=True,
                        )
                        if deleted:
                            self._emit_analytics(
                                pool_key=pool.key,
                                project_id=pool.project_id,
                                zone=zone,
                                template=template_name,
                                repo=effective_repo,
                                app_key=self.app_key,
                                runner_name=runner_name,
                                job_id=job_id,
                                run_id=run_id,
                                job_url=job_url,
                                job_started_at=job_started_at,
                                job_completed_at=job_completed_at,
                                outcome="completed",
                            )
                            return runner_name
                    except Exception as e:
                        last_error = e
                        logger.error(
                            "Failed to delete runner %s in %s/%s: %s, delivery_id: %s",
                            runner_name,
                            pool.project_id,
                            zone,
                            e,
                            delivery_id,
                        )
                if last_error is not None:
                    raise last_error
                if pool.zones:
                    self._emit_analytics(
                        pool_key=pool.key,
                        project_id=pool.project_id,
                        zone="",
                        template=template_name,
                        repo=effective_repo,
                        app_key=self.app_key,
                        runner_name=runner_name,
                        job_id=job_id,
                        run_id=run_id,
                        job_url=job_url,
                        job_started_at=job_started_at,
                        job_completed_at=job_completed_at,
                        outcome="completed",
                    )
                return runner_name
            logger.warning("Runner %s references unknown pool_key '%s'; falling back.", runner_name, pool_key)

        # Legacy runner name without pool_key: try configured pools until found/deleted (404 ignored).
        seen_targets = set()
        last_legacy_error = None
        for pool in self.pool_store.get_pools(include_archived=True):
            for zone in pool.zones:
                target = (pool.project_id, zone)
                if target in seen_targets:
                    continue
                seen_targets.add(target)
                try:
                    deleted = self.gcloud_client.delete_runner_instance(
                        runner_name,
                        delivery_id=delivery_id,
                        project_id=pool.project_id,
                        zone=zone,
                        ignore_not_found=True,
                    )
                    if deleted:
                        self._emit_analytics(
                            pool_key=pool.key,
                            project_id=pool.project_id,
                            zone=zone,
                            template=template_name,
                            repo=effective_repo,
                            app_key=self.app_key,
                            runner_name=runner_name,
                            job_id=job_id,
                            run_id=run_id,
                            job_url=job_url,
                            job_started_at=job_started_at,
                            job_completed_at=job_completed_at,
                            outcome="completed",
                        )
                        return runner_name
                except Exception as e:
                    last_legacy_error = e
                    logger.error(
                        "Failed legacy delete of %s in %s/%s: %s, delivery_id: %s",
                        runner_name,
                        pool.project_id,
                        zone,
                        e,
                        delivery_id,
                    )
        if last_legacy_error is not None:
            raise last_legacy_error
        return runner_name
