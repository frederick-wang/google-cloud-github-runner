"""
Optional Firestore REST v1 analytics service for tracking runner pool dispatch history.
"""
from collections import defaultdict
from datetime import datetime, timezone
import logging
import os
import threading

from app.clients.gcloud_client import GCloudClient, region_from_zone

logger = logging.getLogger(__name__)

FIRESTORE_API_BASE = "https://firestore.googleapis.com/v1"
FIRESTORE_TIMEOUT = 10
COLLECTION_NAME = "runner_events"
MAX_STORED_EVENTS = 500
PRUNE_EVERY_N_WRITES = 20


def _to_firestore_fields(event):
    """Convert a flat string/int dict into Firestore REST v1 field map."""
    fields = {}
    for key, val in event.items():
        if val is None:
            continue
        if isinstance(val, bool):
            fields[key] = {"booleanValue": val}
        elif isinstance(val, int):
            fields[key] = {"integerValue": str(val)}
        else:
            fields[key] = {"stringValue": str(val)}
    return fields


def _from_firestore_doc(doc):
    """Parse a Firestore REST v1 document into a plain dict."""
    raw_fields = doc.get("fields") or {}
    parsed = {"_name": doc.get("name", "")}
    for key, typed in raw_fields.items():
        if "stringValue" in typed:
            parsed[key] = typed["stringValue"]
        elif "integerValue" in typed:
            parsed[key] = int(typed["integerValue"])
        elif "booleanValue" in typed:
            parsed[key] = bool(typed["booleanValue"])
        elif "doubleValue" in typed:
            parsed[key] = float(typed["doubleValue"])
    return parsed


class AnalyticsService:
    """Direct Firestore REST v1 client (default OFF; free-tier ordinary DELETE pruning)."""

    _write_counter = 0
    _counter_lock = threading.Lock()

    def __init__(self, project_id=None, region=None):
        self.project_id = project_id or os.environ.get("GOOGLE_CLOUD_PROJECT") or ""
        zone = os.environ.get("GOOGLE_CLOUD_ZONE", "us-central1-a")
        self.region = region or region_from_zone(zone) or "us-central1"

    @property
    def _documents_url(self):
        return f"{FIRESTORE_API_BASE}/projects/{self.project_id}/databases/(default)/documents"

    def setup_command(self, service_account_email=None):
        create_cmd = (
            f"gcloud firestore databases describe --database='(default)' --project={self.project_id} "
            f">/dev/null 2>&1 || gcloud firestore databases create --database='(default)' "
            f"--project={self.project_id} --location={self.region} --type=firestore-native"
        )
        cmds = [
            f"gcloud services enable firestore.googleapis.com --project={self.project_id}",
            f"({create_cmd})",
        ]
        if service_account_email:
            cmds.append(
                f"gcloud projects add-iam-policy-binding {self.project_id} "
                f"--member=serviceAccount:{service_account_email} --role=roles/datastore.user"
            )
        return " && ".join(cmds)

    def probe_database(self, service_account_email=None):
        """Check whether the (default) Firestore Native database is reachable."""
        if not self.project_id:
            return False, "GOOGLE_CLOUD_PROJECT is not set"
        session = GCloudClient._get_session()
        url = f"{self._documents_url}/{COLLECTION_NAME}"
        try:
            resp = session.request("GET", url, params={"pageSize": 1}, timeout=FIRESTORE_TIMEOUT)
        except Exception as e:
            return False, f"Firestore unreachable: {e}"
        if resp.status_code == 200:
            return True, ""
        cmd = self.setup_command(service_account_email=service_account_email)
        if resp.status_code == 404:
            return False, cmd
        return False, f"Firestore error ({resp.status_code}): {cmd}"

    def record_event(self, event, timeout=FIRESTORE_TIMEOUT):
        """Record a runner lifecycle event non-fatally and prune periodically via free DELETE."""
        if not self.project_id:
            return False
        payload = dict(event)
        payload.setdefault("created_at", datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
        session = GCloudClient._get_session()
        url = f"{self._documents_url}/{COLLECTION_NAME}"
        try:
            resp = session.request(
                "POST",
                url,
                json={"fields": _to_firestore_fields(payload)},
                timeout=timeout,
            )
            if resp.status_code >= 400:
                logger.warning("Firestore record_event failed (%s): %s", resp.status_code, resp.text[:200])
                return False
        except Exception as e:
            logger.warning("Firestore record_event exception: %s", e)
            return False

        with self._counter_lock:
            AnalyticsService._write_counter += 1
        return True

    def maybe_prune(self, max_events=MAX_STORED_EVENTS):
        """Prune old events when enough writes accumulated, for use outside webhook requests."""
        should_prune = False
        with self._counter_lock:
            if AnalyticsService._write_counter >= PRUNE_EVERY_N_WRITES:
                AnalyticsService._write_counter = 0
                should_prune = True
        if not should_prune:
            return 0
        try:
            return self.prune_old_events(max_events=max_events)
        except Exception as e:
            logger.warning("Firestore prune_old_events failed: %s", e)
            return 0

    def prune_old_events(self, max_events=MAX_STORED_EVENTS):
        """Delete oldest events beyond max_events using ordinary REST DELETE (free-tier quota)."""
        session = GCloudClient._get_session()
        query = {
            "structuredQuery": {
                "from": [{"collectionId": COLLECTION_NAME}],
                "orderBy": [{"field": {"fieldPath": "created_at"}, "direction": "DESCENDING"}],
                "offset": int(max_events),
                "limit": 100,
                "select": {"fields": [{"fieldPath": "created_at"}]},
            }
        }
        resp = session.request(
            "POST",
            f"{self._documents_url}:runQuery",
            json=query,
            timeout=FIRESTORE_TIMEOUT,
        )
        if resp.status_code >= 400:
            return 0
        deleted = 0
        for row in resp.json() or []:
            doc = row.get("document")
            if not doc or not doc.get("name"):
                continue
            del_url = f"{FIRESTORE_API_BASE}/{doc['name']}"
            del_resp = session.request("DELETE", del_url, timeout=FIRESTORE_TIMEOUT)
            if del_resp.status_code < 400:
                deleted += 1
        return deleted

    def get_summary(self, limit=50):
        """Return per-pool aggregated counts and the latest runner events."""
        if not self.project_id:
            return {"by_pool": [], "recent": []}
        session = GCloudClient._get_session()
        query = {
            "structuredQuery": {
                "from": [{"collectionId": COLLECTION_NAME}],
                "orderBy": [{"field": {"fieldPath": "created_at"}, "direction": "DESCENDING"}],
                "limit": 200,
            }
        }
        resp = session.request(
            "POST",
            f"{self._documents_url}:runQuery",
            json=query,
            timeout=FIRESTORE_TIMEOUT,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Firestore query failed ({resp.status_code}): {resp.text[:200]}")

        events = []
        stats = defaultdict(
            lambda: {"pool_key": "", "created": 0, "completed": 0, "failover": 0, "failed": 0, "last_used_at": ""}
        )
        for row in resp.json() or []:
            doc = row.get("document")
            if not doc:
                continue
            item = _from_firestore_doc(doc)
            events.append(item)
            pool_key = item.get("pool_key") or "default"
            bucket = stats[pool_key]
            bucket["pool_key"] = pool_key
            outcome = item.get("outcome", "")
            if outcome in ("created", "completed", "failover", "failed"):
                bucket[outcome] += 1
            created_at = item.get("created_at", "")
            if created_at > bucket["last_used_at"]:
                bucket["last_used_at"] = created_at

        meta_by_runner = {}
        for item in events:
            rn = item.get("runner_name")
            if not rn:
                continue
            entry = meta_by_runner.setdefault(rn, {"template": "", "repo": "", "app_key": ""})
            if not entry["template"] and item.get("template"):
                entry["template"] = item["template"]
            if not entry["repo"] and item.get("repo"):
                entry["repo"] = item["repo"]
            if not entry["app_key"] and item.get("app_key"):
                entry["app_key"] = item["app_key"]

        for item in events:
            rn = item.get("runner_name")
            if rn and rn in meta_by_runner:
                ref = meta_by_runner[rn]
                if not item.get("template") and ref["template"]:
                    item["template"] = ref["template"]
                if not item.get("repo") and ref["repo"]:
                    item["repo"] = ref["repo"]
                if not item.get("app_key") and ref["app_key"]:
                    item["app_key"] = ref["app_key"]

        by_pool = sorted(stats.values(), key=lambda row: row["pool_key"])
        return {"by_pool": by_pool, "recent": events[:limit]}
