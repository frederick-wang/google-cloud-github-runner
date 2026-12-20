"""
Worker pool configuration store, stateless weighted routing, cooldowns, and pending state.
"""
from dataclasses import dataclass, field
import json
import logging
import os
import random
import re
import tempfile
import threading
import time
from urllib.parse import quote

import requests

from app.clients.gcloud_client import GCloudClient, region_from_zone, sanitize_label_value
from app.utils.deadline import capped_timeout

logger = logging.getLogger(__name__)

GCS_API_BASE = "https://storage.googleapis.com/storage/v1"
GCS_UPLOAD_BASE = "https://storage.googleapis.com/upload/storage/v1"
GCS_TIMEOUT = 15
CONFIG_CACHE_TTL = 10.0
DEFAULT_COOLDOWN_SECONDS = 90.0
RECONCILE_LEASE_OBJECT = "reconcile_lease.json"
RECONCILE_LEASE_TTL_SECONDS = 210.0
JOB_CLAIMS_PREFIX = "claims"

_POOL_KEY_RE = re.compile(r"^[a-z0-9]{1,12}$")
_PROJECT_ID_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
_ZONE_RE = re.compile(r"^[a-z]+-[a-z0-9]+-[a-z]$")
_RUNNER_DEPENDABOT_POOL_RE = re.compile(r"^gcp-runner-dependabot-([a-z0-9]{1,12})-[0-9a-f]{16}$")
_RUNNER_STANDARD_POOL_RE = re.compile(r"^gcp-runner-([a-z0-9]{1,12})-[0-9a-f]{16}$")


class PoolStoreConflictError(Exception):
    """Raised when an optimistic concurrency write (ifGenerationMatch) conflicts."""


class PoolStoreTransientWriteError(RuntimeError):
    """Raised when a GCS write fails with a retryable 429 or 5xx status."""


@dataclass
class PoolConfig:
    """Configuration for one GCP worker project and its same-region zones."""

    key: str
    project_id: str
    zones: list
    weight: int = 100
    enabled: bool = True
    archived: bool = False
    allowed_templates: list = field(default_factory=list)

    @property
    def region(self):
        return region_from_zone(self.zones[0])

    def validate(self):
        if not _POOL_KEY_RE.match(self.key) or self.key == "dependabot":
            raise ValueError(f"Invalid pool key: {self.key!r}")
        if not _PROJECT_ID_RE.match(self.project_id):
            raise ValueError(f"Invalid GCP project_id: {self.project_id!r}")
        if not isinstance(self.zones, list) or not self.zones:
            raise ValueError("Pool must specify at least one zone")
        regions = set()
        for zone in self.zones:
            if not isinstance(zone, str) or not _ZONE_RE.match(zone):
                raise ValueError(f"Invalid GCP zone: {zone!r}")
            regions.add(region_from_zone(zone))
        if len(regions) != 1:
            raise ValueError("All zones in a pool must belong to the same region")
        if not isinstance(self.weight, int) or isinstance(self.weight, bool) or not (0 <= self.weight <= 1000):
            raise ValueError("Pool weight must be an integer between 0 and 1000")
        if not isinstance(self.enabled, bool) or not isinstance(self.archived, bool):
            raise ValueError("enabled and archived must be booleans")
        if not isinstance(self.allowed_templates, list):
            raise ValueError("allowed_templates must be a list of strings")

    def allows_template(self, template_name):
        if not self.allowed_templates or "*" in self.allowed_templates:
            return True
        if template_name in self.allowed_templates:
            return True
        norm = sanitize_label_value(template_name)
        return any(sanitize_label_value(t) == norm for t in self.allowed_templates)

    def to_dict(self):
        return {
            "key": self.key,
            "project_id": self.project_id,
            "zones": list(self.zones),
            "weight": int(self.weight),
            "enabled": bool(self.enabled),
            "archived": bool(self.archived),
            "allowed_templates": list(self.allowed_templates),
        }

    @classmethod
    def from_dict(cls, data):
        raw_templates = [t.strip() for t in (data.get("allowed_templates") or []) if str(t).strip()]
        allowed_templates = [] if "*" in raw_templates else raw_templates
        pool = cls(
            key=str(data.get("key", "")).strip().lower(),
            project_id=str(data.get("project_id", "")).strip(),
            zones=[z.strip() for z in (data.get("zones") or []) if str(z).strip()],
            weight=int(data.get("weight", 100)),
            enabled=bool(data.get("enabled", True)),
            archived=bool(data.get("archived", False)),
            allowed_templates=allowed_templates,
        )
        pool.validate()
        return pool


def parse_runner_pool_key(runner_name):
    """Extract pool_key from a pool-encoded runner name, or None for legacy names."""
    if not runner_name or not isinstance(runner_name, str):
        return None
    dep_match = _RUNNER_DEPENDABOT_POOL_RE.match(runner_name)
    if dep_match:
        return dep_match.group(1)
    std_match = _RUNNER_STANDARD_POOL_RE.match(runner_name)
    if std_match and std_match.group(1) != "dependabot":
        return std_match.group(1)
    return None


def _default_pending_doc():
    return {
        "inflight_ops": [],
        "queued_retries": [],
        "last_delivery_check_ts": 0.0,
        "delivery_watermarks": {},
        "redelivery_attempts": {},
        "last_full_sweep_ts": 0.0,
        "last_full_sweep_by_app": {},
    }


_cooldown_lock = threading.Lock()
_cooldowns = {}


def set_cooldown(project_id, zone=None, seconds=DEFAULT_COOLDOWN_SECONDS, reason="quota"):
    """Place a worker project (zone=None) or specific zone on temporary backoff."""
    scope = zone or "*"
    until = time.monotonic() + float(seconds)
    with _cooldown_lock:
        _cooldowns[(project_id, scope)] = (until, reason)


def get_cooldown_remaining(project_id, zone=None):
    """Return (remaining_seconds, reason) if project or zone is currently cooled down, else (0, '')."""
    now = time.monotonic()
    with _cooldown_lock:
        best_rem = 0.0
        best_reason = ""
        keys = [(project_id, "*")]
        if zone:
            keys.append((project_id, zone))
        for key in keys:
            entry = _cooldowns.get(key)
            if not entry:
                continue
            rem = entry[0] - now
            if rem <= 0:
                _cooldowns.pop(key, None)
            elif rem > best_rem:
                best_rem = rem
                best_reason = entry[1]
        return int(best_rem), best_reason


def get_pool_cooldown_remaining(pool):
    """Return max remaining cooldown for the project or all zones in a pool."""
    rem, reason = get_cooldown_remaining(pool.project_id, None)
    if rem > 0:
        return rem, reason
    zone_rems = [get_cooldown_remaining(pool.project_id, z) for z in pool.zones]
    if zone_rems and all(r > 0 for r, _ in zone_rems):
        return min(zone_rems, key=lambda item: item[0])
    return 0, ""


def select_targets(pools, template_name, include_cooled_down=False, rng=None):
    """
    Order eligible (PoolConfig, zone) targets via stateless Efraimidis-Spirakis weighted
    random sampling without replacement, followed by weight=0 standby pools.
    """
    rand = rng or random
    eligible = [
        p for p in pools
        if p.enabled and not p.archived and p.allows_template(template_name)
    ]

    weighted = [p for p in eligible if p.weight > 0]
    standby = [p for p in eligible if p.weight == 0]

    weighted_ordered = sorted(
        weighted,
        key=lambda p: max(rand.random(), 1e-12) ** (1.0 / float(p.weight)),
        reverse=True,
    )
    ordered_pools = weighted_ordered + standby

    ready = []
    cooled = []
    for pool in ordered_pools:
        for zone in pool.zones:
            rem, _ = get_cooldown_remaining(pool.project_id, zone)
            if rem > 0:
                cooled.append((pool, zone))
            else:
                ready.append((pool, zone))

    return ready + cooled if include_cooled_down else ready


class PoolStore:
    """Reads and atomically writes pools.json and pending.json in GCS or local filesystem."""

    _config_cache = {}
    _cache_lock = threading.Lock()
    _write_metrics = {"conflicts_412": 0, "rate_limits_429": 0, "write_failures": 0}
    _metrics_lock = threading.Lock()

    def __init__(self, bucket=None, local_path=None):
        self.bucket = (
            bucket if bucket is not None else (os.environ.get("POOL_CONFIG_BUCKET") or "").strip()
        )
        self.local_path = (
            local_path if local_path is not None else (os.environ.get("POOL_CONFIG_PATH") or "").strip()
        )

    @property
    def is_persistent(self):
        return bool(self.bucket or self.local_path)

    @classmethod
    def clear_caches(cls):
        with cls._cache_lock:
            cls._config_cache.clear()
        with cls._metrics_lock:
            for k in cls._write_metrics:
                cls._write_metrics[k] = 0
        with _cooldown_lock:
            _cooldowns.clear()

    @classmethod
    def _inc_metric(cls, key):
        with cls._metrics_lock:
            cls._write_metrics[key] = cls._write_metrics.get(key, 0) + 1
            return cls._write_metrics[key]

    def _cache_key(self):
        return (self.bucket, self.local_path)

    def _invalidate_config_cache(self):
        with self._cache_lock:
            self._config_cache.pop(self._cache_key(), None)

    def _local_dir(self):
        if self.local_path.endswith(".json"):
            return os.path.dirname(self.local_path) or "."
        return self.local_path

    def _local_files(self):
        if self.local_path.endswith(".json"):
            pools_file = self.local_path
            pending_file = os.path.join(self._local_dir(), "pending.json")
        else:
            pools_file = os.path.join(self.local_path, "pools.json")
            pending_file = os.path.join(self.local_path, "pending.json")
        return pools_file, pending_file

    def _local_lease_file(self):
        return os.path.join(self._local_dir(), RECONCILE_LEASE_OBJECT)

    @staticmethod
    def _claim_object_name(app_key, scope, job_id):
        safe_app = sanitize_label_value(app_key or "default")
        safe_scope = sanitize_label_value(scope or "global")
        safe_job = sanitize_label_value(str(job_id))
        return f"{JOB_CLAIMS_PREFIX}/{safe_app}-{safe_scope}-{safe_job}.json"

    def _local_claim_file(self, object_name):
        return os.path.join(self._local_dir(), object_name)

    def _default_config_doc(self):
        project_id = os.environ.get("GOOGLE_CLOUD_PROJECT") or ""
        zone = os.environ.get("GOOGLE_CLOUD_ZONE", "us-central1-a")
        pools = []
        if project_id and _PROJECT_ID_RE.match(project_id):
            pools.append(
                PoolConfig(
                    key="default",
                    project_id=project_id,
                    zones=[zone],
                    weight=100,
                    enabled=True,
                ).to_dict()
            )
        return {"analytics_firestore_enabled": False, "pools": pools}

    def _gcs_read_json(self, object_name):
        session = GCloudClient._get_session()
        encoded = quote(object_name, safe="")
        meta_url = f"{GCS_API_BASE}/b/{self.bucket}/o/{encoded}"
        meta_resp = session.request("GET", meta_url, timeout=capped_timeout(GCS_TIMEOUT))
        if meta_resp.status_code == 404:
            return None, "0"
        if meta_resp.status_code >= 400:
            raise RuntimeError(f"GCS metadata read failed ({meta_resp.status_code}): {meta_resp.text[:200]}")
        generation = str(meta_resp.json().get("generation", "0"))

        media_resp = session.request(
            "GET",
            meta_url,
            params={"alt": "media", "generation": generation},
            timeout=capped_timeout(GCS_TIMEOUT),
        )
        if media_resp.status_code == 404:
            raise PoolStoreConflictError(
                f"Object {object_name} generation {generation} disappeared during read"
            )
        if media_resp.status_code >= 400:
            raise RuntimeError(f"GCS media read failed ({media_resp.status_code}): {media_resp.text[:200]}")
        return media_resp.json(), generation

    def _gcs_write_json(self, object_name, payload, expected_generation=None):
        session = GCloudClient._get_session()
        url = f"{GCS_UPLOAD_BASE}/b/{self.bucket}/o"
        params = {"uploadType": "media", "name": object_name}
        if expected_generation is not None:
            params["ifGenerationMatch"] = str(expected_generation)
        raw = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
        resp = session.request(
            "POST",
            url,
            params=params,
            data=raw,
            headers={"Content-Type": "application/json"},
            timeout=capped_timeout(GCS_TIMEOUT),
        )
        if resp.status_code == 412:
            raise PoolStoreConflictError(f"Concurrent modification detected on {object_name}")
        if resp.status_code == 429:
            count = self._inc_metric("rate_limits_429")
            logger.warning("GCS write rate-limited (429) on %s (total_429=%d)", object_name, count)
            raise PoolStoreTransientWriteError(f"GCS write rate-limited (429): {resp.text[:200]}")
        if resp.status_code >= 500:
            count = self._inc_metric("write_failures")
            logger.error(
                "GCS write failed (%d) on %s (total_write_failures=%d)",
                resp.status_code,
                object_name,
                count,
            )
            raise PoolStoreTransientWriteError(f"GCS write failed ({resp.status_code}): {resp.text[:200]}")
        if resp.status_code >= 400:
            count = self._inc_metric("write_failures")
            logger.error(
                "GCS write failed (%d) on %s (total_write_failures=%d)",
                resp.status_code,
                object_name,
                count,
            )
            raise RuntimeError(f"GCS write failed ({resp.status_code}): {resp.text[:200]}")
        return str(resp.json().get("generation", "0"))

    def _local_read_json(self, path):
        if not os.path.exists(path):
            return None, "0"
        st = os.stat(path)
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f), str(st.st_mtime_ns)

    def _local_write_json(self, path, payload, expected_generation=None):
        parent = os.path.dirname(path) or "."
        os.makedirs(parent, exist_ok=True)
        prev_mtime_ns = os.stat(path).st_mtime_ns if os.path.exists(path) else 0
        if expected_generation is not None:
            current_gen = str(prev_mtime_ns) if prev_mtime_ns else "0"
            if current_gen != str(expected_generation):
                raise PoolStoreConflictError(f"Concurrent modification detected on {path}")
        fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, sort_keys=True)
            if prev_mtime_ns and os.stat(tmp_path).st_mtime_ns <= prev_mtime_ns:
                bumped = prev_mtime_ns + 1
                os.utime(tmp_path, ns=(bumped, bumped))
            os.replace(tmp_path, path)
        except Exception:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise
        return str(os.stat(path).st_mtime_ns)

    def load_config(self, bypass_cache=False):
        """Load (config_dict, generation) for pools.json with short TTL caching."""
        if not self.is_persistent:
            return self._default_config_doc(), "0"

        now = time.monotonic()
        if not bypass_cache:
            with self._cache_lock:
                cached = self._config_cache.get(self._cache_key())
                if cached and cached[0] > now:
                    return json.loads(json.dumps(cached[1])), cached[2]

        if self.bucket:
            doc, gen = self._gcs_read_json("pools.json")
        else:
            pools_file, _ = self._local_files()
            doc, gen = self._local_read_json(pools_file)

        if doc is None:
            doc = self._default_config_doc()
            gen = "0"

        doc.setdefault("analytics_firestore_enabled", False)
        doc.setdefault("pools", [])

        with self._cache_lock:
            self._config_cache[self._cache_key()] = (now + CONFIG_CACHE_TTL, doc, gen)
        return json.loads(json.dumps(doc)), gen

    def save_config(self, doc, expected_generation=None):
        """Validate and atomically persist pools.json."""
        if not self.is_persistent:
            raise RuntimeError("Pool persistence is not configured (set POOL_CONFIG_BUCKET or POOL_CONFIG_PATH)")

        pools = [PoolConfig.from_dict(p) for p in doc.get("pools") or []]
        keys = [p.key for p in pools]
        if len(keys) != len(set(keys)):
            raise ValueError("Duplicate pool keys are not allowed")

        normalized = {
            "analytics_firestore_enabled": bool(doc.get("analytics_firestore_enabled", False)),
            "pools": [p.to_dict() for p in pools],
        }
        if self.bucket:
            gen = self._gcs_write_json("pools.json", normalized, expected_generation=expected_generation)
        else:
            pools_file, _ = self._local_files()
            gen = self._local_write_json(pools_file, normalized, expected_generation=expected_generation)

        self._invalidate_config_cache()
        return gen

    def get_pools(self, include_archived=True, bypass_cache=False):
        """Return list of validated PoolConfig objects."""
        doc, _ = self.load_config(bypass_cache=bypass_cache)
        pools = [PoolConfig.from_dict(item) for item in doc.get("pools") or []]
        if include_archived:
            return pools
        return [p for p in pools if not p.archived]

    def get_pool(self, key, bypass_cache=False):
        """Return PoolConfig matching key (including archived pools), or None."""
        for pool in self.get_pools(include_archived=True, bypass_cache=bypass_cache):
            if pool.key == key:
                return pool
        return None

    def is_analytics_enabled(self):
        doc, _ = self.load_config()
        return bool(doc.get("analytics_firestore_enabled", False))

    def remove_or_archive_pool(self, key, active_vm_count, has_pending=False, expected_generation=None):
        """Archive an active pool first; hard-remove only an already-archived drained pool."""
        doc, gen = self.load_config(bypass_cache=True)
        if expected_generation is not None and str(gen) != str(expected_generation):
            raise PoolStoreConflictError("Concurrent modification detected on pools.json")
        pools = doc.get("pools") or []
        found = False
        new_pools = []
        action = "missing"
        for item in pools:
            if item.get("key") != key:
                new_pools.append(item)
                continue
            found = True
            if not item.get("archived") or active_vm_count > 0 or has_pending:
                item["enabled"] = False
                item["archived"] = True
                new_pools.append(item)
                action = "archived"
            else:
                action = "removed"
        if not found:
            raise KeyError(f"Pool '{key}' not found")
        doc["pools"] = new_pools
        self.save_config(doc, expected_generation=gen)
        return action

    def load_pending(self):
        """Load (pending_dict, generation) for pending.json."""
        if not self.is_persistent:
            return _default_pending_doc(), "0"
        if self.bucket:
            doc, gen = self._gcs_read_json("pending.json")
        else:
            _, pending_file = self._local_files()
            doc, gen = self._local_read_json(pending_file)
        if doc is None:
            return _default_pending_doc(), "0"
        merged = _default_pending_doc()
        merged.update(doc)
        return merged, gen

    def save_pending(self, doc, expected_generation=None):
        """Atomically persist pending.json."""
        if not self.is_persistent:
            return "0"
        if self.bucket:
            return self._gcs_write_json("pending.json", doc, expected_generation=expected_generation)
        _, pending_file = self._local_files()
        return self._local_write_json(pending_file, doc, expected_generation=expected_generation)

    def mutate_pending(self, mutator_fn, max_attempts=6):
        """Read-modify-write pending.json with jittered optimistic concurrency retries."""
        if not self.is_persistent:
            return None
        conflicts = 0
        for attempt in range(max_attempts):
            try:
                doc, gen = self.load_pending()
                result = mutator_fn(doc)
                self.save_pending(doc, expected_generation=gen)
                if conflicts:
                    logger.info("GCS pending.json write succeeded after %d 412 conflict(s)", conflicts)
                return result
            except PoolStoreConflictError:
                conflicts += 1
                total_412 = self._inc_metric("conflicts_412")
                logger.warning(
                    "GCS pending.json 412 conflict (attempt %d/%d, total_412=%d)",
                    attempt + 1,
                    max_attempts,
                    total_412,
                )
                if attempt == max_attempts - 1:
                    total_fail = self._inc_metric("write_failures")
                    logger.error(
                        "GCS pending.json write failed after %d 412 conflict(s) (total_write_failures=%d)",
                        conflicts,
                        total_fail,
                    )
                    raise
                time.sleep(random.uniform(0.03, 0.08) * (attempt + 1))
        return None

    def try_acquire_reconcile_lease(self, owner_id, ttl_seconds=RECONCILE_LEASE_TTL_SECONDS, now=None):
        """Acquire an exclusive cross-instance reconcile lease in reconcile_lease.json via CAS."""
        if not self.is_persistent:
            return True, "0"

        now_ts = float(now if now is not None else time.time())
        try:
            if self.bucket:
                doc, gen = self._gcs_read_json(RECONCILE_LEASE_OBJECT)
            else:
                doc, gen = self._local_read_json(self._local_lease_file())
        except PoolStoreConflictError:
            return False, None

        if isinstance(doc, dict):
            expires_at = float(doc.get("expires_at") or 0.0)
            current_owner = doc.get("owner")
            if expires_at > now_ts and current_owner and current_owner != owner_id:
                return False, None

        payload = {
            "owner": owner_id,
            "acquired_at": now_ts,
            "expires_at": now_ts + float(ttl_seconds),
        }
        try:
            if self.bucket:
                new_gen = self._gcs_write_json(RECONCILE_LEASE_OBJECT, payload, expected_generation=gen)
            else:
                new_gen = self._local_write_json(self._local_lease_file(), payload, expected_generation=gen)
            return True, new_gen
        except PoolStoreConflictError:
            return False, None

    def renew_reconcile_lease(self, owner_id, expected_generation, ttl_seconds=RECONCILE_LEASE_TTL_SECONDS, now=None):
        """Extend an active reconcile lease in-place via CAS; return (True, new_gen) or (False, None)."""
        if not self.is_persistent:
            return True, "0"
        if expected_generation is None:
            return False, None
        now_ts = float(now if now is not None else time.time())
        payload = {
            "owner": owner_id,
            "acquired_at": now_ts,
            "expires_at": now_ts + float(ttl_seconds),
        }
        try:
            if self.bucket:
                new_gen = self._gcs_write_json(
                    RECONCILE_LEASE_OBJECT, payload, expected_generation=expected_generation
                )
            else:
                new_gen = self._local_write_json(
                    self._local_lease_file(), payload, expected_generation=expected_generation
                )
            return True, new_gen
        except PoolStoreConflictError:
            return False, None

    def release_reconcile_lease(self, owner_id, expected_generation):
        """Release a previously acquired reconcile lease if this owner still holds expected_generation."""
        if not self.is_persistent or expected_generation is None:
            return
        payload = {"owner": owner_id, "acquired_at": 0.0, "expires_at": 0.0}
        try:
            if self.bucket:
                self._gcs_write_json(RECONCILE_LEASE_OBJECT, payload, expected_generation=expected_generation)
            else:
                self._local_write_json(self._local_lease_file(), payload, expected_generation=expected_generation)
        except PoolStoreConflictError:
            logger.info("Reconcile lease generation already changed before release (owner=%s)", owner_id)
        except Exception as e:
            logger.warning("Failed to release reconcile lease (owner=%s): %s", owner_id, e)

    def try_acquire_job_claim(self, app_key, scope, job_id, ttl_seconds=90.0, now=None):
        """Acquire a per-job cross-instance CAS claim under claims/ without touching pending.json."""
        if not self.is_persistent or job_id is None:
            return True, "0", None

        object_name = self._claim_object_name(app_key, scope, job_id)
        now_ts = float(now if now is not None else time.time())
        payload = {
            "status": "claimed",
            "runner_name": None,
            "updated_at": now_ts,
            "expires_at": now_ts + float(ttl_seconds),
        }

        try:
            if self.bucket:
                new_gen = self._gcs_write_json(object_name, payload, expected_generation="0")
            else:
                new_gen = self._local_write_json(self._local_claim_file(object_name), payload, expected_generation="0")
            return True, new_gen, None
        except PoolStoreConflictError:
            pass

        try:
            if self.bucket:
                doc, gen = self._gcs_read_json(object_name)
            else:
                doc, gen = self._local_read_json(self._local_claim_file(object_name))
        except PoolStoreConflictError:
            return False, None, None

        if isinstance(doc, dict) and float(doc.get("expires_at") or 0.0) > now_ts:
            return False, None, doc.get("runner_name")

        try:
            if self.bucket:
                new_gen = self._gcs_write_json(object_name, payload, expected_generation=gen)
            else:
                new_gen = self._local_write_json(self._local_claim_file(object_name), payload, expected_generation=gen)
            return True, new_gen, None
        except PoolStoreConflictError:
            return False, None, None

    def finalize_job_claim(
        self, app_key, scope, job_id, runner_name, expected_generation=None, ttl_seconds=1800.0, now=None, max_attempts=3
    ):
        """Record the spawned runner name on an existing job claim with retries on transient write errors."""
        if not self.is_persistent or job_id is None:
            return
        object_name = self._claim_object_name(app_key, scope, job_id)
        now_ts = float(now if now is not None else time.time())
        payload = {
            "status": "spawned",
            "runner_name": runner_name,
            "updated_at": now_ts,
            "expires_at": now_ts + float(ttl_seconds),
        }
        attempts = max(1, int(max_attempts))
        for attempt in range(attempts):
            try:
                if self.bucket:
                    self._gcs_write_json(object_name, payload, expected_generation=expected_generation)
                else:
                    self._local_write_json(
                        self._local_claim_file(object_name), payload, expected_generation=expected_generation
                    )
                return
            except PoolStoreConflictError:
                logger.info("Job claim %s generation changed before finalize (runner=%s)", object_name, runner_name)
                return
            except (TimeoutError, requests.Timeout) as e:
                logger.warning("Timed out finalizing job claim %s (runner=%s): %s", object_name, runner_name, e)
                return
            except (PoolStoreTransientWriteError, requests.ConnectionError) as e:
                if attempt == attempts - 1:
                    logger.warning(
                        "Failed to finalize job claim %s after %d attempt(s) (runner=%s): %s",
                        object_name,
                        attempts,
                        runner_name,
                        e,
                    )
                    return
                # Span GCS's 1-write/sec per-object 429 window (~0.45-0.55s then ~0.90-1.0s).
                time.sleep(0.45 * (attempt + 1) + random.uniform(0.0, 0.1))
            except Exception as e:
                logger.warning("Failed to finalize job claim %s (runner=%s): %s", object_name, runner_name, e)
                return

    def release_job_claim(
        self, app_key, scope, job_id, expected_generation=None, expected_runner_name=None, now=None
    ):
        """Release a job claim via CAS so retries can re-acquire immediately (best-effort)."""
        if not self.is_persistent or job_id is None:
            return
        if expected_generation is None and not expected_runner_name:
            return
        object_name = self._claim_object_name(app_key, scope, job_id)
        now_ts = float(now if now is not None else time.time())
        target_gen = expected_generation
        if target_gen is None:
            try:
                if self.bucket:
                    doc, target_gen = self._gcs_read_json(object_name)
                else:
                    doc, target_gen = self._local_read_json(self._local_claim_file(object_name))
            except PoolStoreConflictError:
                return
            except Exception as e:
                logger.warning("Failed to inspect job claim %s before release: %s", object_name, e)
                return
            if not isinstance(doc, dict) or doc.get("runner_name") != expected_runner_name:
                return

        payload = {
            "status": "released",
            "runner_name": None,
            "updated_at": now_ts,
            "expires_at": 0.0,
        }
        try:
            if self.bucket:
                self._gcs_write_json(object_name, payload, expected_generation=target_gen)
            else:
                self._local_write_json(self._local_claim_file(object_name), payload, expected_generation=target_gen)
        except PoolStoreConflictError:
            logger.info("Job claim %s generation changed before release", object_name)
        except Exception as e:
            logger.warning("Failed to release job claim %s: %s", object_name, e)
