"""
Google Cloud Client for managing GCE instances via Compute Engine REST v1.
"""
from collections import Counter
from dataclasses import dataclass
import logging
import os
import re
import shlex
import threading
import time
import uuid

import google.auth
from google.auth.transport.requests import AuthorizedSession
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from app.utils.deadline import capped_timeout

logger = logging.getLogger(__name__)

COMPUTE_API_HOST = "https://compute.googleapis.com"
COMPUTE_API_BASE = f"{COMPUTE_API_HOST}/compute/v1"
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
REQUEST_TIMEOUT = 30
WAIT_OPERATION_TIMEOUT = 35
TEMPLATE_CACHE_TTL = 60.0

_POOL_KEY_RE = re.compile(r"^[a-z0-9]{1,12}$")


@dataclass(frozen=True)
class TemplateRef:
    """Lightweight reference to a GCE regional instance template."""

    name: str
    self_link: str
    creation_timestamp: str = ""


class GCEApiError(Exception):
    """Error raised when a Compute Engine REST API call or operation fails."""

    def __init__(self, status_code, reason="", message="", errors=None):
        self.status_code = status_code
        self.reason = reason or ""
        self.message = message or ""
        self.errors = errors or []
        detail = self.message or self.reason or f"HTTP {status_code}"
        super().__init__(f"GCE API error ({status_code}, {self.reason}): {detail}")

    def _all_codes(self):
        codes = {self.reason} if self.reason else set()
        for err in self.errors:
            if isinstance(err, dict):
                if err.get("code"):
                    codes.add(str(err["code"]))
                if err.get("reason"):
                    codes.add(str(err["reason"]))
        return codes

    @property
    def is_not_found(self):
        return self.status_code == 404 or "notFound" in self._all_codes()

    @property
    def is_quota_exceeded(self):
        codes = self._all_codes()
        if any(c in ("QUOTA_EXCEEDED", "RATE_LIMIT_EXCEEDED", "quotaExceeded") for c in codes):
            return True
        return "QUOTA_EXCEEDED" in self.message or "Quota" in self.message

    @property
    def is_stockout(self):
        codes = self._all_codes()
        if any(
            c in ("ZONE_RESOURCE_POOL_EXHAUSTED", "ZONE_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS")
            for c in codes
        ):
            return True
        return "ZONE_RESOURCE_POOL_EXHAUSTED" in self.message


def sanitize_label_value(value):
    """Sanitize a string into a valid GCE label value (lowercase [a-z0-9_-], <=63 chars)."""
    cleaned = re.sub(r"[^a-z0-9_-]", "-", str(value).lower())[:63].strip("-")
    return cleaned or "unknown"


def region_from_zone(zone):
    """Extract the GCP region from a zone name (e.g. us-central1-a -> us-central1)."""
    return "-".join(zone.split("-")[:-1])


def _extract_error(response):
    """Build a GCEApiError from an HTTP error response."""
    status = response.status_code
    reason = ""
    message = ""
    errors = []
    try:
        payload = response.json()
    except Exception:
        payload = None

    if isinstance(payload, dict):
        err_obj = payload.get("error")
        if isinstance(err_obj, dict):
            message = err_obj.get("message", "")
            errors = err_obj.get("errors") or []
            if errors and isinstance(errors[0], dict):
                reason = errors[0].get("reason") or errors[0].get("code") or ""
        elif isinstance(err_obj, str):
            message = err_obj
    if not message:
        message = (response.text or "")[:300]
    return GCEApiError(status_code=status, reason=reason, message=message, errors=errors)


def _extract_operation_error(operation):
    """Return a GCEApiError if a GCE operation payload reports an error, else None."""
    if not isinstance(operation, dict):
        return None
    err_obj = operation.get("error")
    if not isinstance(err_obj, dict):
        return None
    errors = err_obj.get("errors") or []
    if not errors:
        return None
    first = errors[0] if isinstance(errors[0], dict) else {}
    code = first.get("code") or first.get("reason") or "OPERATION_ERROR"
    message = first.get("message") or str(errors)
    status_code = operation.get("httpErrorStatusCode") or 400
    return GCEApiError(status_code=status_code, reason=code, message=message, errors=errors)


class GCloudClient:
    """Client for interacting with Google Cloud Compute Engine REST v1 API."""

    _session = None
    _session_lock = threading.Lock()
    _template_cache = {}
    _cache_lock = threading.Lock()

    def __init__(self, project_id=None, zone=None):
        """Initialize GCloudClient with default project and zone configuration."""
        self.project_id = project_id if project_id is not None else os.environ.get("GOOGLE_CLOUD_PROJECT")
        self.zone = zone if zone is not None else os.environ.get("GOOGLE_CLOUD_ZONE", "us-central1-a")
        self.region = region_from_zone(self.zone)
        self.last_operation_name = ""
        self.last_operation_status = ""

        if not self.project_id:
            logger.warning("GOOGLE_CLOUD_PROJECT not set. GCloudClient will not work correctly.")

    @classmethod
    def clear_caches(cls):
        """Reset shared AuthorizedSession and template lookup caches (for tests)."""
        with cls._session_lock:
            cls._session = None
        with cls._cache_lock:
            cls._template_cache.clear()

    @classmethod
    def _get_session(cls):
        """Lazily create a shared AuthorizedSession backed by Application Default Credentials."""
        if cls._session is not None:
            return cls._session
        with cls._session_lock:
            if cls._session is None:
                credentials, _ = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
                session = AuthorizedSession(credentials)
                compute_retry = Retry(
                    total=2,
                    connect=0,
                    read=0,
                    status=2,
                    other=0,
                    backoff_factor=0.2,
                    status_forcelist=(502, 503, 504),
                    allowed_methods=frozenset({"GET", "DELETE"}),
                    raise_on_status=False,
                    respect_retry_after_header=False,
                )
                session.mount(COMPUTE_API_HOST, HTTPAdapter(max_retries=compute_retry))
                cls._session = session
        return cls._session

    def _resolve_target(self, project_id=None, zone=None, region=None):
        proj = project_id or self.project_id
        resolved_zone = zone or self.zone
        resolved_region = region or (region_from_zone(resolved_zone) if resolved_zone else self.region)
        return proj, resolved_zone, resolved_region

    def _request(self, method, path, params=None, json_body=None, timeout=REQUEST_TIMEOUT):
        url = f"{COMPUTE_API_BASE}{path}"
        session = self._get_session()
        effective_timeout = capped_timeout(timeout)
        response = session.request(method, url, params=params, json=json_body, timeout=effective_timeout)
        if response.status_code >= 400:
            raise _extract_error(response)
        if not response.content:
            return {}
        return response.json()

    def list_templates(self, project_id=None, region=None):
        """List all regional instance templates in the target project and region."""
        proj, _, reg = self._resolve_target(project_id=project_id, region=region)
        items = []
        page_token = None
        while True:
            params = {}
            if page_token:
                params["pageToken"] = page_token
            data = self._request("GET", f"/projects/{proj}/regions/{reg}/instanceTemplates", params=params)
            items.extend(data.get("items") or [])
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return items

    def find_template(self, template_name, project_id=None, region=None):
        """
        Find the newest matching regional instance template by name prefix.

        Args:
            template_name (str): The runner label / template prefix to search for.
            project_id (str, optional): Target GCP project ID.
            region (str, optional): Target GCP region.

        Returns:
            TemplateRef or None: The matching template reference, or None if not found.
        """
        proj, _, reg = self._resolve_target(project_id=project_id, region=region)
        cache_key = (proj, reg, template_name)
        now = time.monotonic()

        with self._cache_lock:
            cached = self._template_cache.get(cache_key)
            if cached and cached[0] > now:
                return cached[1]

        prefix = sanitize_label_value(template_name)
        pattern = re.compile(f"^{re.escape(prefix)}-\\d{{14,}}[a-z0-9]*$")

        items = self.list_templates(project_id=proj, region=reg)
        matches = [
            item for item in items
            if item.get("name") == prefix or pattern.match(item.get("name", ""))
        ]
        if not matches:
            return None

        matches.sort(key=lambda item: (item.get("creationTimestamp", ""), item.get("name", "")), reverse=True)
        newest = matches[0]
        ref = TemplateRef(
            name=newest["name"],
            self_link=newest["selfLink"],
            creation_timestamp=newest.get("creationTimestamp", ""),
        )

        with self._cache_lock:
            self._template_cache[cache_key] = (now + TEMPLATE_CACHE_TTL, ref)
        return ref

    @staticmethod
    def new_instance_name(template, pool_key=None):
        """Return a fresh runner/instance name for the given template."""
        instance_uuid = uuid.uuid4().hex[:16]
        is_dependabot = template.name.startswith("dependabot")
        if pool_key is not None:
            if not _POOL_KEY_RE.match(pool_key) or pool_key == "dependabot":
                raise ValueError(f"Invalid pool_key: {pool_key!r}")
            if is_dependabot:
                return f"gcp-runner-dependabot-{pool_key}-{instance_uuid}"
            return f"gcp-runner-{pool_key}-{instance_uuid}"
        if is_dependabot:
            return f"gcp-runner-dependabot-{instance_uuid}"
        return f"gcp-runner-{instance_uuid}"

    def create_runner_instance(
        self,
        jit_config,
        template,
        instance_name,
        instance_label=None,
        delivery_id=None,
        runner_label=None,
        wait_for_operation=False,
        project_id=None,
        zone=None,
        app_key=None,
        request_id=None,
    ):
        """
        Create a new GCE instance for a GitHub Actions runner.

        Returns:
            str: The name of the created instance.
        """
        proj, target_zone, _ = self._resolve_target(project_id=project_id, zone=zone)
        logger.info(
            "Creating GCE instance %s in %s/%s with template %s, delivery_id: %s",
            instance_name,
            proj,
            target_zone,
            template.self_link,
            delivery_id,
        )

        body = {"name": instance_name}
        labels = {}
        if instance_label is not None:
            owner, repo = instance_label.split("/", 1)
            labels["gha-owner"] = sanitize_label_value(owner)
            labels["gha-repo"] = sanitize_label_value(repo)
            labels["gha-runner"] = sanitize_label_value(runner_label or template.name)
        if app_key:
            labels["gha-app"] = sanitize_label_value(app_key)
        if labels:
            body["labels"] = labels

        startup_script = (
            "cd /actions-runner && "
            f"sudo -u runner ./run.sh --jitconfig {shlex.quote(jit_config)}"
        )
        body["metadata"] = {
            "items": [
                {"key": "startup-script", "value": startup_script},
                {"key": "vmDnsSetting", "value": "ZonalOnly"},
                {"key": "block-project-ssh-keys", "value": "true"},
            ]
        }

        params = {
            "sourceInstanceTemplate": template.self_link,
            "requestId": request_id or str(uuid.uuid4()),
        }

        self.last_operation_name = ""
        self.last_operation_status = ""
        try:
            operation = self._request(
                "POST",
                f"/projects/{proj}/zones/{target_zone}/instances",
                params=params,
                json_body=body,
            )
            op_name = operation.get("name", "")
            self.last_operation_name = op_name
            self.last_operation_status = operation.get("status", "")
            logger.info(
                "Instance creation operation started: %s, delivery_id: %s",
                op_name,
                delivery_id,
            )
            sync_err = _extract_operation_error(operation)
            if sync_err is not None:
                raise sync_err
            if wait_for_operation and op_name:
                try:
                    waited = self._request(
                        "POST",
                        f"/projects/{proj}/zones/{target_zone}/operations/{op_name}/wait",
                        timeout=WAIT_OPERATION_TIMEOUT,
                    )
                except (requests.RequestException, TimeoutError, GCEApiError) as wait_err:
                    logger.warning(
                        "Operation wait did not complete cleanly after insert succeeded for %s (%s): %s; "
                        "leaving operation in flight",
                        instance_name,
                        op_name,
                        wait_err,
                    )
                    self.last_operation_status = "RUNNING"
                    return instance_name
                wait_op_err = _extract_operation_error(waited)
                if wait_op_err is not None:
                    raise wait_op_err
                self.last_operation_status = (
                    waited.get("status") if isinstance(waited, dict) else ""
                ) or "RUNNING"
            return instance_name
        except Exception as e:
            logger.error(
                "Failed to create instance: %s, delivery_id: %s", e, delivery_id
            )
            raise

    def get_zone_operation(self, operation_name, project_id=None, zone=None):
        """Fetch the status and any errors of a zonal GCE operation."""
        proj, target_zone, _ = self._resolve_target(project_id=project_id, zone=zone)
        data = self._request(
            "GET",
            f"/projects/{proj}/zones/{target_zone}/operations/{operation_name}",
        )
        err = _extract_operation_error(data)
        return {
            "name": data.get("name", operation_name),
            "status": data.get("status", "UNKNOWN"),
            "error": err,
            "errors": (data.get("error") or {}).get("errors") or [],
        }

    def list_runner_instances(self, project_id=None, zone=None, app_key=None):
        """List runner VM instances in a project and zone."""
        proj, target_zone, _ = self._resolve_target(project_id=project_id, zone=zone)
        instances = []
        page_token = None
        sanitized_app = sanitize_label_value(app_key) if app_key else None
        while True:
            params = {}
            if page_token:
                params["pageToken"] = page_token
            data = self._request("GET", f"/projects/{proj}/zones/{target_zone}/instances", params=params)
            for item in data.get("items") or []:
                name = item.get("name", "")
                if not name.startswith("gcp-runner-"):
                    continue
                labels = item.get("labels") or {}
                if sanitized_app is not None:
                    item_app = labels.get("gha-app")
                    if item_app is not None and item_app != sanitized_app:
                        continue
                instances.append(
                    {
                        "name": name,
                        "status": item.get("status", "UNKNOWN"),
                        "creation_timestamp": item.get("creationTimestamp", ""),
                        "machine_type": (item.get("machineType") or "").rsplit("/", 1)[-1],
                        "zone": target_zone,
                        "project_id": proj,
                        "labels": labels,
                    }
                )
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return instances

    def list_runner_status_snapshot(self, project_id=None, zone=None, app_key=None):
        """Return {'booting': Counter, 'running': Counter, 'names': set} in one GCE list call."""
        booting = Counter()
        running = Counter()
        names = set()
        for instance in self.list_runner_instances(project_id=project_id, zone=zone, app_key=app_key):
            name = instance.get("name")
            if name:
                names.add(name)
            status = instance["status"]
            raw_template = (instance.get("labels") or {}).get("gha-runner")
            if not raw_template:
                continue
            template = sanitize_label_value(raw_template)
            if status in ("PROVISIONING", "STAGING"):
                booting[template] += 1
            elif status == "RUNNING":
                running[template] += 1
        return {"booting": booting, "running": running, "names": names}

    def list_runner_status_counts(self, project_id=None, zone=None, app_key=None):
        """Return (booting_counts, running_counts) Counters keyed by normalized gha-runner label."""
        snap = self.list_runner_status_snapshot(project_id=project_id, zone=zone, app_key=app_key)
        return snap["booting"], snap["running"]

    def list_runner_template_counts(self, project_id=None, zone=None, app_key=None):
        """Count active runner instances (PROVISIONING/STAGING/RUNNING) by gha-runner label."""
        booting, running = self.list_runner_status_counts(
            project_id=project_id, zone=zone, app_key=app_key
        )
        return booting + running

    def delete_runner_instance(
        self,
        instance_name,
        delivery_id=None,
        project_id=None,
        zone=None,
        ignore_not_found=True,
    ):
        """
        Delete a GCE instance.

        Args:
            instance_name (str): The name of the instance to delete.
            delivery_id (str): The GitHub webhook delivery ID for log correlation.
            project_id (str, optional): Target GCP project ID.
            zone (str, optional): Target GCP zone.
            ignore_not_found (bool): Treat 404 (already deleted/preempted) as clean success.

        Returns:
            bool: True if a deletion operation was started, False if already absent (404).
        """
        proj, target_zone, _ = self._resolve_target(project_id=project_id, zone=zone)
        logger.info(
            "Deleting GCE instance %s in %s/%s, delivery_id: %s",
            instance_name,
            proj,
            target_zone,
            delivery_id,
        )
        try:
            operation = self._request(
                "DELETE",
                f"/projects/{proj}/zones/{target_zone}/instances/{instance_name}",
            )
            logger.info(
                "Instance deletion operation started: %s, delivery_id: %s",
                operation.get("name", ""),
                delivery_id,
            )
            return True
        except GCEApiError as e:
            if ignore_not_found and e.is_not_found:
                logger.info(
                    "Instance %s already deleted or preempted in %s/%s, delivery_id: %s",
                    instance_name,
                    proj,
                    target_zone,
                    delivery_id,
                )
                return False
            logger.error(
                "Failed to delete instance %s: %s, delivery_id: %s",
                instance_name,
                e,
                delivery_id,
            )
            raise
        except Exception as e:
            logger.error(
                "Failed to delete instance %s: %s, delivery_id: %s",
                instance_name,
                e,
                delivery_id,
            )
            raise

    def get_project_quotas(self, project_id=None, region=None):
        """Fetch live global and regional Compute Engine quotas for a project."""
        proj, _, reg = self._resolve_target(project_id=project_id, region=region)
        proj_data = self._request("GET", f"/projects/{proj}")
        region_data = self._request("GET", f"/projects/{proj}/regions/{reg}")

        global_map = {
            q["metric"]: (float(q.get("usage", 0.0)), float(q.get("limit", 0.0)))
            for q in proj_data.get("quotas") or []
            if "metric" in q
        }
        region_map = {
            q["metric"]: (float(q.get("usage", 0.0)), float(q.get("limit", 0.0)))
            for q in region_data.get("quotas") or []
            if "metric" in q
        }
        return {
            "cpus_all_regions": global_map.get("CPUS_ALL_REGIONS"),
            "cpus_region": region_map.get("CPUS"),
            "ssd_total_gb": region_map.get("SSD_TOTAL_GB"),
            "instances": region_map.get("INSTANCES"),
        }
