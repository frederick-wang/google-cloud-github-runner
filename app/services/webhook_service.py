"""
Service for processing webhook events and reconciling queued jobs across worker pools.
"""
from collections import Counter
from datetime import datetime, timedelta, timezone
import logging
import re
import threading
import time

from app.clients import GCloudClient, GitHubClient
from app.clients.gcloud_client import GCEApiError
from app.clients.github_client import match_runner_label
from app.services.analytics_service import AnalyticsService
from app.services.app_registry import build_github_client, is_multi_app_configured, load_github_apps
from app.services.pool_service import (
    PoolStore,
    parse_runner_pool_key,
    select_targets,
    set_cooldown,
)
from app.utils.security import sanitize_github_job_url

logger = logging.getLogger(__name__)

_reconcile_lock = threading.Lock()
_redelivered_ids = set()

WEBHOOK_FAILOVER_BUDGET_SECONDS = 5.5
DELIVERY_CHECK_INTERVAL_SECONDS = 300.0
FULL_SWEEP_INTERVAL_SECONDS = 900.0
STALE_PENDING_SECONDS = 1800.0
ANALYTICS_EMIT_TIMEOUT = 1.5
ANALYTICS_EMIT_BUDGET_SECONDS = 2.0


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
                instance_name = self._handle_queued_job(
                    template_name,
                    repo_name,
                    org_name,
                    delivery_id=delivery_id,
                    job_id=job_id,
                    run_id=run_id,
                    job_url=job_url,
                )
                if instance_name is None and self.pool_store.is_persistent and (org_name or repo_name):
                    return {"action": "queued", "runner_name": None}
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
            logger.warning("Failed to record inflight op %s: %s", op_name, e)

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

        def _append_unique(doc):
            if job_id is not None and any(r.get("job_id") == job_id for r in doc["queued_retries"]):
                return
            doc["queued_retries"].append(entry)

        try:
            self.pool_store.mutate_pending(_append_unique)
        except Exception as e:
            logger.warning("Failed to record queued retry for job %s: %s", job_id, e)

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

        if not self.pool_store.is_persistent:
            return self._spawn_single_project(
                template_name,
                repo_name,
                scope,
                active_gh,
                delivery_id=delivery_id,
                wait_for_operation=wait_for_operation,
            )

        pools = self.pool_store.get_pools(include_archived=False)
        targets = select_targets(pools, template_name, include_cooled_down=False)
        if not targets:
            logger.warning(
                "No available worker pool targets for '%s' (all paused or cooled down); queueing retry. delivery_id: %s",
                template_name,
                delivery_id,
            )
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

        deadline = time.monotonic() + WEBHOOK_FAILOVER_BUDGET_SECONDS if not wait_for_operation else None
        attempted_any = False
        analytics_events = []

        try:
            for pool, zone in targets:
                if deadline is not None and attempted_any and time.monotonic() >= deadline:
                    logger.warning("Webhook failover deadline reached for %s, delivery_id: %s", template_name, delivery_id)
                    break
                attempted_any = True
                try:
                    template = self.gcloud_client.find_template(
                        template_name, project_id=pool.project_id, region=pool.region
                    )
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
                jit_config, runner_id = active_gh.generate_jit_config(
                    instance_name, [template_name], delivery_id=delivery_id, **scope
                )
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
                    continue

                if not wait_for_operation:
                    op_name = getattr(self.gcloud_client, "last_operation_name", "")
                    if isinstance(op_name, str) and op_name:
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

    def reconcile_queued_jobs(self, force_sweep=False):
        """Reconcile inflight operations, queued retries, missed webhooks, and queue deficits."""
        if not _reconcile_lock.acquire(blocking=False):
            logger.info("Reconcile already running; skipping this tick")
            return []
        try:
            if not self.pool_store.is_persistent:
                return self._sweep_single_app(self.github_client, app_key=self.app_key)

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

            created.extend(self._process_pending_state(gh_clients, default_gh, now))

            pending_doc, _ = self.pool_store.load_pending()
            last_delivery_ts = float(pending_doc.get("last_delivery_check_ts") or 0.0)
            last_sweep_ts = float(pending_doc.get("last_full_sweep_ts") or 0.0)

            if now - last_delivery_ts >= DELIVERY_CHECK_INTERVAL_SECONDS:
                since = last_delivery_ts if last_delivery_ts > 0 else (now - DELIVERY_CHECK_INTERVAL_SECONDS)
                for app_key, gh_client in gh_clients.items():
                    try:
                        redelivered = gh_client.redeliver_failed_webhooks(since, _redelivered_ids)
                        if redelivered:
                            logger.info("Reconcile redelivered %d webhook(s) for app %s", len(redelivered), app_key)
                    except Exception as e:
                        logger.warning("Reconcile webhook delivery check failed for app %s: %s", app_key, e)
                self.pool_store.mutate_pending(lambda doc: doc.__setitem__("last_delivery_check_ts", now))

            if force_sweep or (now - last_sweep_ts >= FULL_SWEEP_INTERVAL_SECONDS):
                for app_key, gh_client in gh_clients.items():
                    try:
                        created.extend(self._sweep_single_app(gh_client, app_key=app_key))
                    except Exception as e:
                        logger.error("Reconcile full sweep failed for app %s: %s", app_key, e)
                self.pool_store.mutate_pending(lambda doc: doc.__setitem__("last_full_sweep_ts", now))

            return created
        finally:
            _reconcile_lock.release()
            try:
                if self.pool_store.is_persistent and self.pool_store.is_analytics_enabled():
                    AnalyticsService().maybe_prune()
            except Exception as e:
                logger.warning("Analytics prune failed: %s", e)

    def _process_pending_state(self, gh_clients, default_gh, now):
        """Check inflight GCE operations and retry queued jobs from pending.json."""
        pending_doc, _ = self.pool_store.load_pending()
        inflight = list(pending_doc.get("inflight_ops") or [])
        retries = list(pending_doc.get("queued_retries") or [])
        if not inflight and not retries:
            return []

        remaining_ops = []
        new_retries = []
        for op in inflight:
            created_at = float(op.get("created_at") or 0.0)
            if created_at and (now - created_at) > STALE_PENDING_SECONDS:
                continue
            try:
                status_info = self.gcloud_client.get_zone_operation(
                    op["op_name"], project_id=op["project_id"], zone=op["zone"]
                )
            except GCEApiError as e:
                if e.is_not_found:
                    continue
                remaining_ops.append(op)
                continue
            except Exception as e:
                logger.warning("Failed to inspect inflight op %s: %s", op.get("op_name"), e)
                remaining_ops.append(op)
                continue

            if status_info["status"] != "DONE":
                # Keep waiting while GCE operation is still PENDING/RUNNING; never delete JIT or double-spawn.
                remaining_ops.append(op)
                continue

            if status_info["error"] is None:
                continue

            # Definitively failed asynchronously on GCE: apply cooldown, clean up JIT, and re-queue if still queued.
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

        all_retries = retries + new_retries
        remaining_retries = []
        created = []
        for item in all_retries:
            created_at = float(item.get("created_at") or 0.0)
            if created_at and (now - created_at) > STALE_PENDING_SECONDS:
                continue
            entry_app_key = item.get("app_key")
            gh_client = gh_clients.get(entry_app_key) if entry_app_key else default_gh
            if gh_client is None:
                logger.warning("Dropping queued retry for unknown app_key %r", entry_app_key)
                continue
            if item.get("repo") and item.get("job_id") is not None:
                try:
                    status = gh_client.get_job_status(item["repo"], item["job_id"])
                    if status != "queued":
                        continue
                except Exception as e:
                    logger.warning("Reconcile job status check failed for %s: %s", item.get("job_id"), e)
                    remaining_retries.append(item)
                    continue
            try:
                name = self._handle_queued_job(
                    item["template_name"],
                    item.get("repo"),
                    item.get("org"),
                    delivery_id="reconcile-retry",
                    wait_for_operation=True,
                    job_id=item.get("job_id"),
                    run_id=item.get("run_id"),
                    job_url=item.get("job_url", ""),
                    gh_client=gh_client,
                    app_key=item.get("app_key", "default"),
                )
                if name:
                    created.append(name)
                else:
                    remaining_retries.append(item)
            except Exception as e:
                logger.error("Reconcile retry failed for %s: %s", item.get("repo"), e)
                remaining_retries.append(item)

        def _update_pending(doc):
            doc["inflight_ops"] = remaining_ops
            doc["queued_retries"] = remaining_retries

        self.pool_store.mutate_pending(_update_pending)
        return created

    def _sweep_single_app(self, gh_client, app_key="default"):
        """Run full queued-job deficit sweep for one GitHub App installation."""
        snapshot = self._get_jobs_snapshot(gh_client)
        jobs = snapshot["queued"]
        in_progress_counts = snapshot["in_progress_counts"]
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=30)
        by_template = {}
        for job in jobs:
            created = job.get("created_at")
            if created and datetime.fromisoformat(created.replace("Z", "+00:00")) > cutoff:
                continue
            template = job.get("template") or match_runner_label(job.get("labels", []))
            if template:
                by_template.setdefault(template, []).append(job)
        if not by_template:
            return []

        booting_counts, running_counts = self._get_vm_status_counts(app_key=app_key)
        created = []
        for template, template_jobs in by_template.items():
            unmatched_vms = booting_counts.get(template, 0) + max(
                0, running_counts.get(template, 0) - in_progress_counts.get(template, 0)
            )
            deficit = len(template_jobs) - unmatched_vms
            for job in template_jobs[: max(0, deficit)]:
                try:
                    if self.pool_store.is_persistent:
                        name = self._handle_queued_job(
                            template,
                            job["repo"],
                            job.get("org"),
                            delivery_id="reconcile",
                            wait_for_operation=True,
                            job_id=job.get("job_id"),
                            run_id=job.get("run_id"),
                            job_url=job.get("job_url", ""),
                            gh_client=gh_client,
                            app_key=app_key,
                        )
                    else:
                        name = self._handle_queued_job(
                            template,
                            job["repo"],
                            job.get("org"),
                            delivery_id="reconcile",
                            wait_for_operation=True,
                        )
                    if name:
                        created.append(name)
                except Exception as e:
                    logger.error("Reconcile: failed to create runner for %s: %s", job["repo"], e)
        return created

    def _get_jobs_snapshot(self, gh_client=None):
        """Read queued jobs and in-progress counts, compatible with legacy unit test mocks."""
        active_gh = gh_client or self.github_client
        snapshot = active_gh.list_runner_jobs_snapshot()
        if isinstance(snapshot, dict) and "queued" in snapshot:
            return {
                "queued": snapshot["queued"],
                "in_progress_counts": snapshot.get("in_progress_counts") or Counter(),
            }
        return {
            "queued": active_gh.list_queued_gcp_jobs(),
            "in_progress_counts": Counter(),
        }

    def _get_vm_status_counts(self, app_key=None):
        """Aggregate (booting, running) VM counts across configured worker pools."""
        if not self.pool_store.is_persistent:
            status_counts = self.gcloud_client.list_runner_status_counts()
            if isinstance(status_counts, tuple) and len(status_counts) == 2:
                return status_counts
            return Counter(self.gcloud_client.list_runner_template_counts()), Counter()

        total_booting = Counter()
        total_running = Counter()
        filter_app = app_key if is_multi_app_configured() else None
        for pool in self.pool_store.get_pools(include_archived=False):
            for zone in pool.zones:
                try:
                    booting, running = self.gcloud_client.list_runner_status_counts(
                        project_id=pool.project_id, zone=zone, app_key=filter_app
                    )
                    total_booting.update(booting)
                    total_running.update(running)
                except Exception as e:
                    logger.warning(
                        "Reconcile failed to count VMs in pool %s (%s/%s): %s",
                        pool.key,
                        pool.project_id,
                        zone,
                        e,
                    )
        return total_booting, total_running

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
                return runner_name

        pool_key = parse_runner_pool_key(runner_name)
        if pool_key:
            pool = self.pool_store.get_pool(pool_key)
            if pool:
                had_error = False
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
                        had_error = True
                        logger.error(
                            "Failed to delete runner %s in %s/%s: %s, delivery_id: %s",
                            runner_name,
                            pool.project_id,
                            zone,
                            e,
                            delivery_id,
                        )
                if pool.zones and not had_error:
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
                    logger.error(
                        "Failed legacy delete of %s in %s/%s: %s, delivery_id: %s",
                        runner_name,
                        pool.project_id,
                        zone,
                        e,
                        delivery_id,
                    )
        return runner_name
