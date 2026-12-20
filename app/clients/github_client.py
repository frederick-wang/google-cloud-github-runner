"""
GitHub Client for authenticating and interacting with the GitHub API.
"""
from collections import Counter, OrderedDict
from datetime import datetime, timezone
import logging
import os
import threading
import time

import jwt
import requests

from app.utils.deadline import capped_timeout
from app.utils.security import sanitize_github_job_url

REQUEST_TIMEOUT = 30  # seconds
DEFAULT_RUNNER_GROUP_ID = 1  # GitHub's built-in "Default" runner group
TOKEN_REFRESH_MARGIN = 300  # refresh 5 minutes before expiry
DEFAULT_TOKEN_TTL = 3300  # 55 minutes when expires_at is absent
DELIVERY_CUTOFF_SECONDS = 20.0
MAX_DELIVERY_HOLD_SECONDS = 1800.0
MAX_DELIVERY_PAGES = 10
MAX_REDELIVERY_ATTEMPTS = 2
MAX_TRACKED_REDELIVERIES = 2048

logger = logging.getLogger(__name__)


def match_runner_label(labels):
    """Return the managed runner label (gcp-* or dependabot) from a job's labels."""
    if not labels:
        return None
    for label in labels:
        if label.startswith("gcp-"):
            return label
        if label.lower() == "dependabot":
            return "dependabot"
    return None


def _parse_iso_timestamp(value):
    """Parse an ISO-8601 UTC timestamp string into a Unix epoch float."""
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


class GitHubClient:
    """Client for authenticated interactions with the GitHub API as a GitHub App."""

    _token_cache = {}
    _runner_group_cache = {}
    _redelivered_delivery_ids = OrderedDict()
    _redelivery_guid_attempts = OrderedDict()
    _cache_lock = threading.Lock()

    def __init__(
        self,
        app_id=None,
        installation_id=None,
        private_key=None,
        private_key_path=None,
        webhook_secret=None,
        runner_group=None,
        app_key="default",
    ):
        """Initialize GitHubClient with explicit credentials or environment configuration."""
        self.app_key = app_key
        self.app_id = app_id if app_id is not None else os.environ.get("GITHUB_APP_ID")
        self.installation_id = (
            installation_id if installation_id is not None else os.environ.get("GITHUB_INSTALLATION_ID")
        )
        self.private_key = private_key if private_key is not None else os.environ.get("GITHUB_PRIVATE_KEY")
        self.private_key_path = (
            private_key_path if private_key_path is not None else os.environ.get("GITHUB_PRIVATE_KEY_PATH")
        )
        self.webhook_secret = (
            webhook_secret if webhook_secret is not None else os.environ.get("GITHUB_WEBHOOK_SECRET")
        )
        self.project_id = os.environ.get("GOOGLE_CLOUD_PROJECT")
        raw_group = runner_group if runner_group is not None else os.environ.get("GITHUB_RUNNER_GROUP", "")
        self.runner_group = (raw_group or "").strip()
        self._runner_group_ids = {}
        self.last_delivery_cutoff = None
        self.last_delivery_truncated = False
        self.last_delivery_aborted = False
        self.last_delivery_post_sweep_cutoff = None

        if not all([self.app_id, self.installation_id]) or not (self.private_key_path or self.private_key):
            logger.warning("GitHub App configuration missing.")

    @classmethod
    def clear_caches(cls):
        """Clear cached installation tokens, runner group IDs, and redelivery tracking (for tests)."""
        with cls._cache_lock:
            cls._token_cache.clear()
            cls._runner_group_cache.clear()
            cls._redelivered_delivery_ids.clear()
            cls._redelivery_guid_attempts.clear()

    def _get_private_key(self):
        """
        Retrieve the GitHub App private key.

        Returns:
            str: The private key content.

        Raises:
            ValueError: If no private key source is configured.
        """
        if self.private_key:
            return self.private_key
        elif self.private_key_path:
            with open(self.private_key_path, "r") as f:
                return f.read()
        else:
            raise ValueError("No private key source configured.")

    def _generate_jwt(self):
        """Generates a JWT for GitHub App authentication."""
        try:
            private_key = self._get_private_key()

            payload = {
                "iat": int(time.time()),
                "exp": int(time.time()) + (10 * 60),
                "iss": str(self.app_id),
            }

            encoded_jwt = jwt.encode(payload, private_key, algorithm="RS256")
            return encoded_jwt
        except Exception as e:
            logger.error(f"Error generating JWT: {e}")
            raise

    def get_installation_access_token(self):
        """Obtain a cached installation access token, refreshing before expiry."""
        cache_key = (str(self.app_id), str(self.installation_id))
        now = time.time()
        with self._cache_lock:
            cached = self._token_cache.get(cache_key)
            if cached and cached[0] > now + TOKEN_REFRESH_MARGIN:
                return cached[1]

        jwt_token = self._generate_jwt()
        headers = {
            "Authorization": f"Bearer {jwt_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        url = f"https://api.github.com/app/installations/{self.installation_id}/access_tokens"

        response = requests.post(url, headers=headers, timeout=capped_timeout(REQUEST_TIMEOUT))
        response.raise_for_status()
        data = response.json()
        token = data["token"]
        expires_at = _parse_iso_timestamp(data.get("expires_at")) or (now + DEFAULT_TOKEN_TTL)

        with self._cache_lock:
            self._token_cache[cache_key] = (expires_at, token)
        return token

    def _api_headers(self):
        """Return headers authenticated with an installation access token."""
        return {
            "Authorization": f"Bearer {self.get_installation_access_token()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _app_jwt_headers(self):
        """Return headers authenticated with the GitHub App JWT."""
        return {
            "Authorization": f"Bearer {self._generate_jwt()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    @staticmethod
    def _actions_url(org_name=None, repo_name=None):
        """Return the Actions API base URL for an organization or repository."""
        if org_name:
            return f"https://api.github.com/orgs/{org_name}/actions"
        if repo_name:
            return f"https://api.github.com/repos/{repo_name}/actions"
        raise ValueError("Either org_name or repo_name must be provided")

    def _get_runner_group_id(self, org_name, headers):
        """Resolve GITHUB_RUNNER_GROUP to its ID (cached); falls back to the default group."""
        if not self.runner_group:
            return DEFAULT_RUNNER_GROUP_ID
        if not org_name:
            logger.warning("Runner groups only exist for organizations; using the default group.")
            return DEFAULT_RUNNER_GROUP_ID

        cache_key = (str(self.app_id), org_name, self.runner_group)
        if cache_key in self._runner_group_ids:
            return self._runner_group_ids[cache_key]
        with self._cache_lock:
            if cache_key in self._runner_group_cache:
                group_id = self._runner_group_cache[cache_key]
                self._runner_group_ids[cache_key] = group_id
                return group_id

        url = f"https://api.github.com/orgs/{org_name}/actions/runner-groups"
        page = 1
        while True:
            response = requests.get(
                url,
                headers=headers,
                params={"per_page": 100, "page": page},
                timeout=capped_timeout(REQUEST_TIMEOUT),
            )
            response.raise_for_status()
            groups = response.json().get("runner_groups", [])
            for group in groups:
                if group.get("name") == self.runner_group:
                    group_id = group["id"]
                    self._runner_group_ids[cache_key] = group_id
                    with self._cache_lock:
                        self._runner_group_cache[cache_key] = group_id
                    return group_id
            if len(groups) < 100:
                break
            page += 1
        raise ValueError(f"Runner group '{self.runner_group}' not found in organization {org_name}")

    def generate_jit_config(self, runner_name, labels, org_name=None, repo_name=None, delivery_id=None):
        """Create a single-use JIT runner config; returns (encoded_jit_config, runner_id)."""
        headers = self._api_headers()
        url = f"{self._actions_url(org_name, repo_name)}/runners/generate-jitconfig"
        body = {
            "name": runner_name,
            "runner_group_id": self._get_runner_group_id(org_name, headers),
            "labels": labels,
            "work_folder": "_work",
        }
        logger.info(
            "Create JIT config for runner %s in %s, delivery_id: %s",
            runner_name,
            org_name or repo_name,
            delivery_id,
        )
        response = requests.post(
            url, headers=headers, json=body, timeout=capped_timeout(REQUEST_TIMEOUT)
        )
        response.raise_for_status()
        data = response.json()
        return data["encoded_jit_config"], data["runner"]["id"]

    def list_installation_repositories(self, headers=None, should_continue=None):
        """Return the installation's repositories as {'name', 'org'} dicts."""
        headers = headers or self._api_headers()
        repos = []
        page = 1
        while True:
            if should_continue is not None and not should_continue():
                raise TimeoutError("Repository listing aborted by reconcile deadline or lease loss")
            response = requests.get(
                "https://api.github.com/installation/repositories",
                headers=headers,
                params={"per_page": 100, "page": page},
                timeout=capped_timeout(REQUEST_TIMEOUT),
            )
            response.raise_for_status()
            repositories = response.json().get("repositories", [])
            for item in repositories:
                owner = item.get("owner") or {}
                repos.append(
                    {
                        "name": item["full_name"],
                        "org": owner.get("login") if owner.get("type") == "Organization" else None,
                    }
                )
            if len(repositories) < 100:
                return repos
            page += 1

    def list_runner_jobs_snapshot(self, should_continue=None):
        """Return queued managed jobs, in-progress template counts, and error status across the installation."""
        queued_jobs = []
        in_progress_counts = Counter()
        seen_runs = set()
        had_errors = False
        aborted = False
        if should_continue is not None and not should_continue():
            return {"queued": queued_jobs, "in_progress_counts": in_progress_counts, "had_errors": True}
        try:
            headers = self._api_headers()
            repos = self.list_installation_repositories(headers=headers, should_continue=should_continue)
        except TimeoutError:
            return {"queued": queued_jobs, "in_progress_counts": in_progress_counts, "had_errors": True}

        for repo in repos:
            if should_continue is not None and not should_continue():
                had_errors = True
                break
            try:
                for run_status in ("queued", "in_progress"):
                    page = 1
                    while True:
                        if should_continue is not None and not should_continue():
                            had_errors = True
                            aborted = True
                            break
                        response = requests.get(
                            f"https://api.github.com/repos/{repo['name']}/actions/runs",
                            headers=headers,
                            params={"status": run_status, "per_page": 100, "page": page},
                            timeout=capped_timeout(REQUEST_TIMEOUT),
                        )
                        response.raise_for_status()
                        runs = response.json().get("workflow_runs", [])
                        for run in runs:
                            if run["id"] in seen_runs:
                                continue
                            seen_runs.add(run["id"])
                            jobs_page = 1
                            while True:
                                if should_continue is not None and not should_continue():
                                    had_errors = True
                                    aborted = True
                                    break
                                jobs_response = requests.get(
                                    f"https://api.github.com/repos/{repo['name']}/actions/runs/{run['id']}/jobs",
                                    headers=headers,
                                    params={"per_page": 100, "page": jobs_page},
                                    timeout=capped_timeout(REQUEST_TIMEOUT),
                                )
                                jobs_response.raise_for_status()
                                run_jobs = jobs_response.json().get("jobs", [])
                                for job in run_jobs:
                                    labels = job.get("labels", [])
                                    template = match_runner_label(labels)
                                    if not template:
                                        continue
                                    status = job.get("status")
                                    if status == "queued":
                                        queued_jobs.append(
                                            {
                                                "repo": repo["name"],
                                                "org": repo["org"],
                                                "job_id": job.get("id"),
                                                "run_id": job.get("run_id"),
                                                "job_url": sanitize_github_job_url(job.get("html_url")),
                                                "labels": labels,
                                                "template": template,
                                                "created_at": job.get("created_at"),
                                            }
                                        )
                                    elif status == "in_progress":
                                        in_progress_counts[template] += 1
                                if len(run_jobs) < 100:
                                    break
                                jobs_page += 1
                            if aborted:
                                break
                        if aborted or len(runs) < 100:
                            break
                        page += 1
                    if aborted:
                        break
            except TimeoutError:
                had_errors = True
                aborted = True
                break
            except requests.HTTPError as e:
                status_code = e.response.status_code if e.response is not None else None
                if status_code in (401, 403, 429):
                    raise
                had_errors = True
                logger.warning("Failed to scan %s: %s", repo["name"], e)
            except requests.RequestException as e:
                had_errors = True
                logger.warning("Failed to scan %s: %s", repo["name"], e)
            if aborted:
                break
        return {"queued": queued_jobs, "in_progress_counts": in_progress_counts, "had_errors": had_errors}

    def list_queued_gcp_jobs(self):
        """Return queued workflow jobs carrying a managed runner label across the installation."""
        return self.list_runner_jobs_snapshot()["queued"]

    def get_job_status(self, repo_name, job_id):
        """Return the current status of a specific GitHub Actions job, or None if 404."""
        response = requests.get(
            f"https://api.github.com/repos/{repo_name}/actions/jobs/{job_id}",
            headers=self._api_headers(),
            timeout=REQUEST_TIMEOUT,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json().get("status")

    def redeliver_failed_webhooks(
        self, since_timestamp, attempted_ids=None, now=None, guid_attempts=None, should_continue=None
    ):
        """Redeliver recent failed workflow_job webhook deliveries using the App JWT.

        Paginates unfiltered GET /app/hook/deliveries (per_page=100, no status=failure)
        via Link cursor headers until older than since_timestamp, filters failed/timed-out
        deliveries client-side, skips guids with a newer 2xx delivery, fires at most one
        retry per guid per tick, isolates individual /attempts errors (re-raising 401/403/429),
        and enforces MAX_REDELIVERY_ATTEMPTS per delivery guid.
        """
        now_ts = float(now if now is not None else datetime.now(timezone.utc).timestamp())
        cutoff = now_ts - DELIVERY_CUTOFF_SECONDS
        self.last_delivery_cutoff = None
        self.last_delivery_truncated = False
        self.last_delivery_aborted = False
        self.last_delivery_post_sweep_cutoff = None

        headers = self._app_jwt_headers()
        app_scope = str(self.app_id or self.app_key)
        url = "https://api.github.com/app/hook/deliveries"
        params = {"per_page": 100}
        redelivered = []
        succeeded_guids = set()
        tick_attempted_guids = set()
        earliest_failed_retry_ts = None
        truncated = False
        aborted = False

        for page_idx in range(MAX_DELIVERY_PAGES):
            if should_continue is not None and not should_continue():
                aborted = True
                break
            try:
                response = requests.get(
                    url,
                    headers=headers,
                    params=params,
                    timeout=capped_timeout(REQUEST_TIMEOUT),
                )
            except TimeoutError:
                aborted = True
                break
            response.raise_for_status()
            page_items = response.json()
            if not isinstance(page_items, list) or not page_items:
                break

            reached_older = False
            for delivery in page_items:
                if not isinstance(delivery, dict):
                    continue
                delivered_at = _parse_iso_timestamp(delivery.get("delivered_at"))
                if delivered_at is None:
                    continue
                if delivered_at < since_timestamp:
                    reached_older = True
                    continue
                if delivery.get("event") != "workflow_job":
                    continue

                delivery_id = delivery.get("id")
                guid_key = str(delivery.get("guid") or (delivery_id if delivery_id is not None else ""))

                status_code = delivery.get("status_code")
                is_success = False
                if status_code is not None:
                    try:
                        is_success = 200 <= int(status_code) < 300
                    except (TypeError, ValueError):
                        is_success = False
                if is_success:
                    if guid_key:
                        succeeded_guids.add(guid_key)
                    continue

                if delivered_at > cutoff:
                    continue

                if delivery_id is None:
                    continue
                if guid_key in succeeded_guids or guid_key in tick_attempted_guids:
                    continue
                if attempted_ids is not None and delivery_id in attempted_ids:
                    continue

                id_cache_key = (app_scope, delivery_id)
                guid_cache_key = (app_scope, guid_key)
                persisted_attempts = int(guid_attempts.get(guid_key, 0)) if isinstance(guid_attempts, dict) else 0
                with self._cache_lock:
                    if id_cache_key in self._redelivered_delivery_ids:
                        continue
                    in_mem_attempts = self._redelivery_guid_attempts.get(guid_cache_key, 0)
                if max(in_mem_attempts, persisted_attempts) >= MAX_REDELIVERY_ATTEMPTS:
                    continue

                if should_continue is not None and not should_continue():
                    aborted = True
                    break
                try:
                    retry_resp = requests.post(
                        f"https://api.github.com/app/hook/deliveries/{delivery_id}/attempts",
                        headers=headers,
                        timeout=capped_timeout(REQUEST_TIMEOUT),
                    )
                    retry_resp.raise_for_status()
                except TimeoutError:
                    aborted = True
                    break
                except requests.HTTPError as e:
                    resp_obj = getattr(e, "response", None)
                    resp_code = getattr(resp_obj, "status_code", None)
                    if resp_code in (401, 403, 429):
                        raise
                    if resp_code is None or resp_code == 408 or resp_code >= 500:
                        earliest_failed_retry_ts = (
                            delivered_at
                            if earliest_failed_retry_ts is None
                            else min(earliest_failed_retry_ts, delivered_at)
                        )
                    logger.warning("Failed to redeliver webhook delivery %s: %s", delivery_id, e)
                    continue
                except requests.RequestException as e:
                    earliest_failed_retry_ts = (
                        delivered_at
                        if earliest_failed_retry_ts is None
                        else min(earliest_failed_retry_ts, delivered_at)
                    )
                    logger.warning("Failed to redeliver webhook delivery %s: %s", delivery_id, e)
                    continue

                tick_attempted_guids.add(guid_key)
                new_count = max(in_mem_attempts, persisted_attempts) + 1
                if isinstance(guid_attempts, dict):
                    guid_attempts[guid_key] = new_count

                with self._cache_lock:
                    self._redelivered_delivery_ids[id_cache_key] = True
                    self._redelivered_delivery_ids.move_to_end(id_cache_key)
                    while len(self._redelivered_delivery_ids) > MAX_TRACKED_REDELIVERIES:
                        self._redelivered_delivery_ids.popitem(last=False)

                    self._redelivery_guid_attempts[guid_cache_key] = new_count
                    self._redelivery_guid_attempts.move_to_end(guid_cache_key)
                    while len(self._redelivery_guid_attempts) > MAX_TRACKED_REDELIVERIES:
                        self._redelivery_guid_attempts.popitem(last=False)

                if attempted_ids is not None:
                    if isinstance(attempted_ids, OrderedDict):
                        attempted_ids[delivery_id] = True
                        attempted_ids.move_to_end(delivery_id)
                        while len(attempted_ids) > MAX_TRACKED_REDELIVERIES:
                            attempted_ids.popitem(last=False)
                    else:
                        if len(attempted_ids) >= MAX_TRACKED_REDELIVERIES:
                            attempted_ids.clear()
                        attempted_ids.add(delivery_id)

                redelivered.append(delivery_id)

            if aborted or reached_older:
                break
            links = getattr(response, "links", None)
            next_link = links.get("next") if isinstance(links, dict) else None
            next_url = next_link.get("url") if isinstance(next_link, dict) else None
            if not isinstance(next_url, str) or not next_url.startswith("https://api.github.com/"):
                break
            if page_idx == MAX_DELIVERY_PAGES - 1:
                truncated = True
                logger.warning(
                    "Webhook delivery pagination hit MAX_DELIVERY_PAGES=%d; holding delivery watermark",
                    MAX_DELIVERY_PAGES,
                )
                break
            url = next_url
            params = None

        self.last_delivery_aborted = bool(aborted)
        if aborted:
            self.last_delivery_cutoff = None
            self.last_delivery_truncated = False
            self.last_delivery_post_sweep_cutoff = None
            return redelivered

        if earliest_failed_retry_ts is not None:
            bounded_fail_ts = max(now_ts - MAX_DELIVERY_HOLD_SECONDS, earliest_failed_retry_ts)
            effective_cutoff = min(cutoff, bounded_fail_ts)
        else:
            effective_cutoff = cutoff

        self.last_delivery_truncated = bool(truncated)
        self.last_delivery_post_sweep_cutoff = effective_cutoff
        if truncated:
            self.last_delivery_cutoff = None
        else:
            self.last_delivery_cutoff = effective_cutoff
        return redelivered

    def delete_runner(self, runner_id, org_name=None, repo_name=None, delivery_id=None):
        """Delete a registered runner by ID."""
        url = f"{self._actions_url(org_name, repo_name)}/runners/{runner_id}"
        logger.info("Delete runner %s, delivery_id: %s", runner_id, delivery_id)
        response = requests.delete(url, headers=self._api_headers(), timeout=capped_timeout(REQUEST_TIMEOUT))
        if response.status_code == 404:
            logger.info("Runner %s already absent in GitHub, delivery_id: %s", runner_id, delivery_id)
            return
        response.raise_for_status()
