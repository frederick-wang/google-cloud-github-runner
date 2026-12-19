"""
Optional Firestore REST v1 analytics service for tracking runner pool dispatch history.
"""
from collections import defaultdict
from datetime import datetime, timezone
import logging
import os
import threading

from app.clients.gcloud_client import GCloudClient, region_from_zone
from app.utils.security import sanitize_github_job_url

logger = logging.getLogger(__name__)

FIRESTORE_API_BASE = "https://firestore.googleapis.com/v1"
FIRESTORE_TIMEOUT = 10
COLLECTION_NAME = "runner_events"
MAX_STORED_EVENTS = 500
PRUNE_EVERY_N_WRITES = 20
_TIMESTAMP_FLOOR = datetime.min.replace(tzinfo=timezone.utc)


def _parse_timestamp(value):
    """Parse an ISO-8601 timestamp into an aware UTC datetime, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _sort_time(value):
    parsed = _parse_timestamp(value)
    return parsed if parsed is not None else _TIMESTAMP_FLOOR


def _valid_timestamp(value):
    return value if _parse_timestamp(value) is not None else ""


def _seconds_between(start_value, end_value):
    start = _parse_timestamp(start_value)
    end = _parse_timestamp(end_value)
    if start is None or end is None:
        return None
    return max(0, int((end - start).total_seconds()))


def _format_duration(seconds):
    if seconds is None:
        return ""
    hours, remainder = divmod(int(seconds), 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _earliest_event(current, candidate):
    if current is None:
        return candidate
    candidate_ts = _parse_timestamp(candidate.get("created_at", ""))
    current_ts = _parse_timestamp(current.get("created_at", ""))
    if candidate_ts is None:
        return current
    if current_ts is None or candidate_ts < current_ts:
        return candidate
    return current


def _runner_key(item, index):
    return item.get("runner_name") or item.get("_name") or f"event-{index}"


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
        """Return per-pool aggregated counts and folded dispatch records."""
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
        for row in resp.json() or []:
            doc = row.get("document")
            if not doc:
                continue
            events.append(_from_firestore_doc(doc))

        created_pool_by_runner = {}
        for index, item in enumerate(events):
            if item.get("outcome") != "created":
                continue
            runner_key = _runner_key(item, index)
            created_pool_by_runner.setdefault(runner_key, item.get("pool_key") or "default")

        stats = defaultdict(
            lambda: {"pool_key": "", "created": 0, "completed": 0, "failover": 0, "failed": 0, "last_used_at": ""}
        )
        seen_outcomes = set()
        last_used_by_pool = {}
        for index, item in enumerate(events):
            outcome = item.get("outcome", "")
            pool_key = item.get("pool_key") or "default"
            runner_key = _runner_key(item, index)
            created_at = item.get("created_at", "")
            counted = False
            if outcome in ("created", "completed", "failover", "failed"):
                dedupe_key = (runner_key, outcome)
                if dedupe_key not in seen_outcomes:
                    seen_outcomes.add(dedupe_key)
                    count_pool = created_pool_by_runner.get(runner_key) or pool_key
                    bucket = stats[count_pool]
                    bucket["pool_key"] = count_pool
                    bucket[outcome] += 1
                    counted = True
            else:
                bucket = stats[pool_key]
                bucket["pool_key"] = pool_key
                counted = True
            if counted:
                created_ts = _parse_timestamp(created_at)
                current_ts = _parse_timestamp(last_used_by_pool.get(pool_key))
                if created_ts is not None and (current_ts is None or created_ts > current_ts):
                    last_used_by_pool[pool_key] = created_at

        for pool_key, bucket in stats.items():
            bucket["last_used_at"] = last_used_by_pool.get(pool_key, "")

        grouped = {}
        for index, item in enumerate(events):
            runner_key = _runner_key(item, index)
            entry = grouped.get(runner_key)
            if entry is None:
                entry = {
                    "created_event": None,
                    "completed_event": None,
                    "failover_event": None,
                    "failed_event": None,
                    "first_event": item,
                }
                grouped[runner_key] = entry
            outcome = item.get("outcome", "")
            if outcome == "created":
                entry["created_event"] = _earliest_event(entry["created_event"], item)
            elif outcome == "completed":
                entry["completed_event"] = _earliest_event(entry["completed_event"], item)
            elif outcome == "failover":
                entry["failover_event"] = _earliest_event(entry["failover_event"], item)
            elif outcome == "failed":
                entry["failed_event"] = _earliest_event(entry["failed_event"], item)

        folded = []
        for entry in grouped.values():
            created_event = entry["created_event"]
            completed_event = entry["completed_event"]
            failover_event = entry["failover_event"]
            failed_event = entry["failed_event"]
            if completed_event is not None:
                outcome = "completed"
            elif failed_event is not None:
                outcome = "failed"
            elif failover_event is not None:
                outcome = "failover"
            elif created_event is not None:
                outcome = "created"
            else:
                outcome = entry["first_event"].get("outcome", "")

            base_event = (
                created_event or failed_event or failover_event or completed_event or entry["first_event"]
            )
            pool_key = base_event.get("pool_key", "")
            project_id = base_event.get("project_id", "")
            zone = base_event.get("zone", "")
            template = base_event.get("template", "")
            repo = base_event.get("repo", "")
            app_key = base_event.get("app_key", "")
            runner_name = base_event.get("runner_name", "")
            job_id = base_event.get("job_id")
            run_id = base_event.get("run_id")
            job_url = base_event.get("job_url", "")

            if completed_event is not None:
                zone = zone or completed_event.get("zone", "")
                template = template or completed_event.get("template", "")
                app_key = app_key or completed_event.get("app_key", "")
                has_completed_identity = (
                    completed_event.get("job_id") is not None
                    or completed_event.get("run_id") is not None
                    or bool(completed_event.get("job_url"))
                )
                if completed_event.get("repo"):
                    repo = completed_event.get("repo")
                elif has_completed_identity:
                    repo = ""
                job_id = completed_event.get("job_id")
                run_id = completed_event.get("run_id")
                job_url = completed_event.get("job_url") or ""
            elif failed_event is not None:
                zone = zone or failed_event.get("zone", "")
                template = template or failed_event.get("template", "")
                app_key = app_key or failed_event.get("app_key", "")
                repo = failed_event.get("repo") or repo
                failed_job_id = failed_event.get("job_id")
                failed_run_id = failed_event.get("run_id")
                job_id = failed_job_id if failed_job_id is not None else job_id
                run_id = failed_run_id if failed_run_id is not None else run_id
                job_url = sanitize_github_job_url(failed_event.get("job_url")) or sanitize_github_job_url(job_url)
            elif failover_event is not None:
                zone = zone or failover_event.get("zone", "")
                template = template or failover_event.get("template", "")
                app_key = app_key or failover_event.get("app_key", "")
                repo = failover_event.get("repo") or repo
                failover_job_id = failover_event.get("job_id")
                failover_run_id = failover_event.get("run_id")
                job_id = failover_job_id if failover_job_id is not None else job_id
                run_id = failover_run_id if failover_run_id is not None else run_id
                job_url = (
                    sanitize_github_job_url(failover_event.get("job_url")) or sanitize_github_job_url(job_url)
                )

            if created_event is not None:
                created_at = _valid_timestamp(created_event.get("created_at", ""))
            elif completed_event is not None:
                created_at = _valid_timestamp(completed_event.get("job_started_at", ""))
            else:
                created_at = _valid_timestamp(base_event.get("created_at", ""))
            completed_at = (
                _valid_timestamp(completed_event.get("created_at", "")) if completed_event is not None else ""
            )

            duration_seconds = None
            if completed_event is not None:
                if created_event is not None:
                    duration_seconds = _seconds_between(
                        created_event.get("created_at", ""), completed_event.get("created_at", "")
                    )
                else:
                    duration_seconds = _seconds_between(
                        completed_event.get("job_started_at", ""), completed_event.get("job_completed_at", "")
                    )

            reason = ""
            if outcome == "failover" and failover_event is not None:
                reason = failover_event.get("reason", "")
            elif outcome == "failed" and failed_event is not None:
                reason = failed_event.get("reason", "")

            folded.append(
                {
                    "created_at": created_at,
                    "completed_at": completed_at,
                    "pool_key": pool_key,
                    "project_id": project_id,
                    "zone": zone,
                    "template": template,
                    "repo": repo,
                    "app_key": app_key,
                    "outcome": outcome,
                    "reason": reason,
                    "runner_name": runner_name,
                    "job_id": job_id,
                    "run_id": run_id,
                    "job_url": sanitize_github_job_url(job_url),
                    "duration_seconds": duration_seconds,
                    "duration_text": _format_duration(duration_seconds),
                }
            )

        folded.sort(key=lambda item: (_sort_time(item["created_at"]), _sort_time(item["completed_at"])), reverse=True)

        by_pool = sorted(stats.values(), key=lambda row: row["pool_key"])
        return {"by_pool": by_pool, "recent": folded[:limit]}
