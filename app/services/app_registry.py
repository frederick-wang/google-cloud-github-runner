"""
Registry for loading, authenticating, and hot-reloading one or more private GitHub Apps.
"""
import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time

from app.clients.gcloud_client import GCloudClient
from app.clients.github_client import GitHubClient

logger = logging.getLogger(__name__)

_APP_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
SECRET_MANAGER_API_BASE = "https://secretmanager.googleapis.com/v1"
SECRET_MANAGER_TIMEOUT = 15
APPS_CACHE_TTL = 60.0

_apps_cache_lock = threading.Lock()
_apps_cache = {"key": None, "expires_at": 0.0, "apps": None}


@dataclass(frozen=True)
class GitHubAppConfig:
    """Credentials and routing metadata for a single private GitHub App."""

    key: str
    app_id: str
    installation_id: str
    private_key: str = ""
    private_key_path: str = ""
    webhook_secret: str = ""
    runner_group: str = ""

    def to_secret_dict(self):
        return {
            "key": self.key,
            "app_id": self.app_id,
            "installation_id": self.installation_id,
            "private_key": self.private_key,
            "webhook_secret": self.webhook_secret,
            "runner_group": self.runner_group,
        }


def invalidate_apps_cache():
    """Clear in-process Secret Manager apps cache (used after writes and in tests)."""
    with _apps_cache_lock:
        _apps_cache["key"] = None
        _apps_cache["expires_at"] = 0.0
        _apps_cache["apps"] = None


def _secret_manager_target():
    secret_name = (os.environ.get("GITHUB_APPS_SECRET") or "").strip()
    project_id = (os.environ.get("GOOGLE_CLOUD_PROJECT") or "").strip()
    if secret_name and project_id:
        return project_id, secret_name
    return None, None


def can_manage_github_apps():
    """Return True when dynamic Secret Manager storage (GITHUB_APPS_SECRET) is enabled."""
    project_id, secret_name = _secret_manager_target()
    return bool(project_id and secret_name)


def is_multi_app_configured():
    """Return True when GITHUB_APPS_SECRET or GITHUB_APPS_JSON is set in the environment."""
    return can_manage_github_apps() or bool((os.environ.get("GITHUB_APPS_JSON") or "").strip())


def _parse_apps_json(raw):
    parsed = json.loads(raw)
    if not isinstance(parsed, list) or not parsed:
        raise ValueError("GITHUB_APPS_JSON must be a non-empty JSON array")

    apps = []
    seen_keys = set()
    for item in parsed:
        if not isinstance(item, dict):
            raise ValueError("Each entry in GITHUB_APPS_JSON must be an object")
        key = str(item.get("key") or "").strip()
        if not _APP_KEY_RE.match(key):
            raise ValueError(f"Invalid GitHub App key: {key!r}")
        if key in seen_keys:
            raise ValueError(f"Duplicate GitHub App key: {key!r}")
        seen_keys.add(key)
        apps.append(
            GitHubAppConfig(
                key=key,
                app_id=str(item.get("app_id") or "").strip(),
                installation_id=str(item.get("installation_id") or "").strip(),
                private_key=str(item.get("private_key") or ""),
                private_key_path=str(item.get("private_key_path") or ""),
                webhook_secret=str(item.get("webhook_secret") or ""),
                runner_group=str(item.get("runner_group") or "").strip(),
            )
        )
    return apps


def _read_apps_from_secret_manager(project_id, secret_name):
    session = GCloudClient._get_session()
    url = f"{SECRET_MANAGER_API_BASE}/projects/{project_id}/secrets/{secret_name}/versions/latest:access"
    resp = session.request("GET", url, timeout=SECRET_MANAGER_TIMEOUT)
    if resp.status_code >= 400:
        raise RuntimeError(f"Secret Manager access failed ({resp.status_code}): {resp.text[:200]}")
    payload = resp.json().get("payload") or {}
    raw = base64.b64decode(payload.get("data", "")).decode("utf-8")
    return _parse_apps_json(raw)


def load_github_apps(bypass_cache=False):
    """Load configured GitHub Apps from Secret Manager, GITHUB_APPS_JSON, or single-App env vars."""
    project_id, secret_name = _secret_manager_target()
    if project_id and secret_name:
        cache_key = (project_id, secret_name)
        now = time.monotonic()
        if not bypass_cache:
            with _apps_cache_lock:
                if _apps_cache["key"] == cache_key and _apps_cache["expires_at"] > now and _apps_cache["apps"]:
                    return list(_apps_cache["apps"])
        try:
            apps = _read_apps_from_secret_manager(project_id, secret_name)
            with _apps_cache_lock:
                _apps_cache["key"] = cache_key
                _apps_cache["expires_at"] = now + APPS_CACHE_TTL
                _apps_cache["apps"] = list(apps)
            return apps
        except Exception as e:
            logger.warning("Falling back to env GITHUB_APPS_JSON after Secret Manager read error: %s", e)

    raw = (os.environ.get("GITHUB_APPS_JSON") or "").strip()
    if not raw:
        return [
            GitHubAppConfig(
                key="default",
                app_id=os.environ.get("GITHUB_APP_ID") or "",
                installation_id=os.environ.get("GITHUB_INSTALLATION_ID") or "",
                private_key=os.environ.get("GITHUB_PRIVATE_KEY") or "",
                private_key_path=os.environ.get("GITHUB_PRIVATE_KEY_PATH") or "",
                webhook_secret=os.environ.get("GITHUB_WEBHOOK_SECRET") or "",
                runner_group=(os.environ.get("GITHUB_RUNNER_GROUP") or "").strip(),
            )
        ]

    return _parse_apps_json(raw)


def upsert_github_app_in_secret(app_entry):
    """Append or update one GitHub App entry in Secret Manager GITHUB_APPS_SECRET and refresh cache."""
    project_id, secret_name = _secret_manager_target()
    if not (project_id and secret_name):
        raise RuntimeError("Set GITHUB_APPS_SECRET and GOOGLE_CLOUD_PROJECT to manage GitHub Apps from /admin")

    key = str(app_entry.get("key") or "").strip()
    if not _APP_KEY_RE.match(key):
        raise ValueError(f"Invalid GitHub App key: {key!r}")

    existing = load_github_apps(bypass_cache=True)
    merged = []
    replaced = False
    for cfg in existing:
        if cfg.key == key:
            merged.append(
                {
                    "key": key,
                    "app_id": str(app_entry.get("app_id", cfg.app_id) or "").strip(),
                    "installation_id": str(app_entry.get("installation_id", cfg.installation_id) or "").strip(),
                    "private_key": str(app_entry.get("private_key", cfg.private_key) or ""),
                    "webhook_secret": str(app_entry.get("webhook_secret", cfg.webhook_secret) or "").strip(),
                    "runner_group": str(app_entry.get("runner_group", cfg.runner_group) or "").strip(),
                }
            )
            replaced = True
        else:
            merged.append(cfg.to_secret_dict())

    if not replaced:
        merged.append(
            {
                "key": key,
                "app_id": str(app_entry.get("app_id") or "").strip(),
                "installation_id": str(app_entry.get("installation_id") or "").strip(),
                "private_key": str(app_entry.get("private_key") or ""),
                "webhook_secret": str(app_entry.get("webhook_secret") or "").strip(),
                "runner_group": str(app_entry.get("runner_group") or "").strip(),
            }
        )

    serialized = json.dumps(merged, separators=(",", ":"))
    validated = _parse_apps_json(serialized)

    session = GCloudClient._get_session()
    url = f"{SECRET_MANAGER_API_BASE}/projects/{project_id}/secrets/{secret_name}:addVersion"
    encoded = base64.b64encode(serialized.encode("utf-8")).decode("ascii")
    resp = session.request("POST", url, json={"payload": {"data": encoded}}, timeout=SECRET_MANAGER_TIMEOUT)
    if resp.status_code >= 400:
        raise RuntimeError(f"Secret Manager addVersion failed ({resp.status_code}): {resp.text[:200]}")

    with _apps_cache_lock:
        _apps_cache["key"] = (project_id, secret_name)
        _apps_cache["expires_at"] = time.monotonic() + APPS_CACHE_TTL
        _apps_cache["apps"] = list(validated)
    return validated


def remove_github_app_from_secret(app_key):
    """Remove a GitHub App entry from Secret Manager (refusing to remove the last remaining App)."""
    project_id, secret_name = _secret_manager_target()
    if not (project_id and secret_name):
        raise RuntimeError("Set GITHUB_APPS_SECRET and GOOGLE_CLOUD_PROJECT to manage GitHub Apps from /admin")

    existing = load_github_apps(bypass_cache=True)
    remaining = [cfg.to_secret_dict() for cfg in existing if cfg.key != app_key]
    if len(remaining) == len(existing):
        raise KeyError(f"GitHub App '{app_key}' not found")
    if not remaining:
        raise ValueError("Cannot remove the last remaining GitHub App")

    serialized = json.dumps(remaining, separators=(",", ":"))
    validated = _parse_apps_json(serialized)

    session = GCloudClient._get_session()
    url = f"{SECRET_MANAGER_API_BASE}/projects/{project_id}/secrets/{secret_name}:addVersion"
    encoded = base64.b64encode(serialized.encode("utf-8")).decode("ascii")
    resp = session.request("POST", url, json={"payload": {"data": encoded}}, timeout=SECRET_MANAGER_TIMEOUT)
    if resp.status_code >= 400:
        raise RuntimeError(f"Secret Manager addVersion failed ({resp.status_code}): {resp.text[:200]}")

    with _apps_cache_lock:
        _apps_cache["key"] = (project_id, secret_name)
        _apps_cache["expires_at"] = time.monotonic() + APPS_CACHE_TTL
        _apps_cache["apps"] = list(validated)
    return validated


def list_public_apps_metadata(base_url=""):
    """Return non-sensitive metadata for each configured GitHub App (never includes keys or secrets)."""
    clean_base = (base_url or "").rstrip("/")
    multi = is_multi_app_configured()
    result = []
    for cfg in load_github_apps():
        webhook_path = f"/webhook/{cfg.key}" if multi else "/webhook"
        manage_url = (
            f"https://github.com/settings/installations/{cfg.installation_id}"
            if cfg.installation_id
            else ""
        )
        result.append(
            {
                "key": cfg.key,
                "app_id": cfg.app_id,
                "installation_id": cfg.installation_id,
                "runner_group": cfg.runner_group,
                "webhook_url": f"{clean_base}{webhook_path}" if clean_base else webhook_path,
                "ready": bool(cfg.app_id and cfg.installation_id and (cfg.private_key or cfg.private_key_path)),
                "manage_url": manage_url,
            }
        )
    return result


def get_app_by_key(app_key, bypass_cache=False):
    """Return the GitHubAppConfig matching app_key, or None."""
    for app_cfg in load_github_apps(bypass_cache=bypass_cache):
        if app_cfg.key == app_key:
            return app_cfg
    return None


def verify_signature_with_secret(payload_body, signature_header, secret):
    """Verify GitHub X-Hub-Signature-256 HMAC-SHA256 using constant-time comparison."""
    if not secret or not signature_header:
        return False
    digest = hmac.new(secret.encode("utf-8"), msg=payload_body, digestmod=hashlib.sha256).hexdigest()
    expected = "sha256=" + digest
    return hmac.compare_digest(expected, signature_header)


def resolve_app_for_webhook(payload_body, signature_header, app_key_hint=None, target_id_header=None):
    """
    Authenticate an incoming GitHub webhook and return the matching GitHubAppConfig.

    If app_key_hint is provided (from /webhook/<app_key>), only that App's secret is accepted.
    Otherwise X-GitHub-Hook-Installation-Target-ID is used strictly as a lookup hint before
    verifying the HMAC signature against candidate Apps.
    """
    apps = load_github_apps()
    if app_key_hint is not None:
        candidates = [a for a in apps if a.key == app_key_hint]
        if not candidates:
            logger.warning("Unknown GitHub App key in webhook path: %s", app_key_hint)
            return None
        return candidates[0] if verify_signature_with_secret(
            payload_body, signature_header, candidates[0].webhook_secret
        ) else None

    ordered = list(apps)
    if target_id_header:
        hint = str(target_id_header).strip()
        ordered.sort(key=lambda a: 0 if a.app_id == hint else 1)

    for candidate in ordered:
        if verify_signature_with_secret(payload_body, signature_header, candidate.webhook_secret):
            return candidate
    return None


def validate_installation_id(app_config, payload):
    """Verify payload.installation.id matches the configured installation_id when both exist."""
    if not app_config or not app_config.installation_id:
        return True
    installation = payload.get("installation")
    if not isinstance(installation, dict) or installation.get("id") is None:
        return True
    return str(installation["id"]) == str(app_config.installation_id)


def build_github_client(app_config):
    """Instantiate a GitHubClient bound to a specific GitHubAppConfig."""
    return GitHubClient(
        app_id=app_config.app_id,
        installation_id=app_config.installation_id,
        private_key=app_config.private_key or None,
        private_key_path=app_config.private_key_path or None,
        webhook_secret=app_config.webhook_secret or None,
        runner_group=app_config.runner_group,
        app_key=app_config.key,
    )
