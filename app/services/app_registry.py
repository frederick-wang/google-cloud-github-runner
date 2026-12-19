"""
Registry for loading and authenticating one or more private GitHub Apps.
"""
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import os
import re

from app.clients.github_client import GitHubClient

logger = logging.getLogger(__name__)

_APP_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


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


def is_multi_app_configured():
    """Return True when GITHUB_APPS_JSON is set in the environment."""
    return bool((os.environ.get("GITHUB_APPS_JSON") or "").strip())


def load_github_apps():
    """Load configured GitHub Apps from GITHUB_APPS_JSON or single-App env vars."""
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


def get_app_by_key(app_key):
    """Return the GitHubAppConfig matching app_key, or None."""
    for app_cfg in load_github_apps():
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
