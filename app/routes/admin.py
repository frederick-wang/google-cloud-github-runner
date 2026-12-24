"""
Minimalist /admin blueprint for multi-pool management, live diagnostics, onboarding, and opt-in analytics.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import logging
import os
import re
import secrets
import threading
import time
from urllib.parse import urlparse
import urllib.request

from flask import (
    Blueprint,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
import requests

from app.clients.gcloud_client import GCloudClient, region_from_zone, sanitize_label_value
from app.i18n import (
    SUPPORTED_LANGUAGES,
    get_catalog,
    get_lang_dir,
    get_lang_label,
    resolve_lang,
    translate,
)
from app.services.analytics_service import AnalyticsService
from app.services.app_registry import (
    build_github_client,
    can_manage_github_apps,
    get_app_by_key,
    list_public_apps_metadata,
    load_github_apps,
    remove_github_app_from_secret,
    upsert_github_app_in_secret,
)
from app.services.github_service import GitHubService
from app.services.pool_service import (
    PoolConfig,
    PoolStore,
    get_pool_cooldown_remaining,
    parse_runner_pool_key,
)
from app.services.webhook_service import WebhookService
from app.utils.security import sanitize_github_job_url

logger = logging.getLogger(__name__)

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")

LOGIN_WINDOW_SECONDS = 300.0
LOGIN_MAX_FAILURES = 10
QUOTA_CACHE_TTL = 15.0
ANALYTICS_CACHE_TTL = 120.0
MANIFEST_STATE_TTL = 3600.0
SESSION_REFRESH_INTERVAL_SECONDS = 900.0
_RUNNER_NAME_RE = re.compile(r"^gcp-runner-[a-z0-9-]+$")
_APP_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_ORG_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9-]{0,38}$")
_METADATA_SA_URL = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/email"

_login_lock = threading.Lock()
_login_failures = {}
_quota_lock = threading.Lock()
_quota_cache = {}
_analytics_lock = threading.Lock()
_analytics_cache = {"expires_at": 0.0, "summary": None, "error": None}
_identity_lock = threading.Lock()
_cached_sa_email = None


def clear_admin_caches():
    """Clear login rate-limit windows, quota cache, analytics cache, and SA cache (for tests)."""
    global _cached_sa_email
    with _login_lock:
        _login_failures.clear()
    with _quota_lock:
        _quota_cache.clear()
    with _analytics_lock:
        _analytics_cache["expires_at"] = 0.0
        _analytics_cache["summary"] = None
        _analytics_cache["error"] = None
    with _identity_lock:
        _cached_sa_email = None


def _invalidate_analytics_cache():
    with _analytics_lock:
        _analytics_cache["expires_at"] = 0.0
        _analytics_cache["summary"] = None
        _analytics_cache["error"] = None


def _safe_error_summary(exc):
    """Return a concise sanitized error string without leaking query tokens or manifest codes."""
    resp = getattr(exc, "response", None)
    if resp is not None and getattr(resp, "status_code", None):
        return f"Upstream API error (HTTP {resp.status_code})"
    msg = str(exc)
    if "code=" in msg or "/app-manifests/" in msg:
        return "GitHub manifest exchange failed"
    return msg[:180]


def _get_lang():
    """Resolve UI language across supported codes from query param, cookie, or Accept-Language."""
    return resolve_lang(
        request.args.get("lang"),
        request.cookies.get("admin_lang"),
        request.headers.get("Accept-Language"),
    )


_LOGIN_CATALOG_KEYS = frozenset({
    "app.title",
    "tip.lang_select",
    "tip.login_password",
    "tip.login_submit",
})


def _i18n_context(lang, *, login_only=False):
    """Build common Jinja template variables for multi-language SSR & client switching."""
    full_catalog = get_catalog()
    if login_only:
        catalog = {
            "languages": full_catalog["languages"],
            "strings": {
                k: v
                for k, v in full_catalog["strings"].items()
                if k in _LOGIN_CATALOG_KEYS or k.startswith("login.")
            },
        }
    else:
        catalog = full_catalog
    return {
        "lang": lang,
        "lang_dir": get_lang_dir(lang),
        "lang_label": get_lang_label(lang),
        "languages": SUPPORTED_LANGUAGES,
        "i18n_catalog": catalog,
        "t": lambda msg_key, /, **kw: translate(lang, msg_key, **kw),
    }


def _flash_lang(msg_key, category="info", /, **kwargs):
    """Flash a translated message using the current request language."""
    flash(translate(_get_lang(), msg_key, **kwargs), category)


def _get_control_plane_identity():
    """Return (project_id, region, service_account_email) for onboarding snippets."""
    global _cached_sa_email
    project_id = (os.environ.get("GOOGLE_CLOUD_PROJECT") or "").strip()
    zone = (os.environ.get("GOOGLE_CLOUD_ZONE") or "us-central1-a").strip()
    region = region_from_zone(zone) or "us-central1"

    with _identity_lock:
        if _cached_sa_email is not None:
            return project_id, region, _cached_sa_email

    sa_email = ""
    if os.environ.get("K_SERVICE"):
        try:
            req = urllib.request.Request(_METADATA_SA_URL, headers={"Metadata-Flavor": "Google"})
            with urllib.request.urlopen(req, timeout=0.8) as resp:
                sa_email = resp.read().decode("utf-8").strip()
        except Exception:
            sa_email = ""

    if not sa_email and project_id:
        sa_email = f"github-runners-manager@{project_id}.iam.gserviceaccount.com"

    with _identity_lock:
        _cached_sa_email = sa_email
    return project_id, region, sa_email


def _get_configured_admin_password():
    """Return configured admin password, or None if unset or unsafe (matches project ID)."""
    pw = (os.environ.get("ADMIN_PASSWORD") or os.environ.get("SETUP_PASSWORD") or "").strip()
    project_id = (os.environ.get("GOOGLE_CLOUD_PROJECT") or "").strip()
    if not pw:
        return None
    if project_id and secrets.compare_digest(pw, project_id):
        return None
    return pw


def _client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def _is_rate_limited(ip):
    now = time.monotonic()
    cutoff = now - LOGIN_WINDOW_SECONDS
    with _login_lock:
        attempts = [t for t in _login_failures.get(ip, []) if t > cutoff]
        _login_failures[ip] = attempts
        return len(attempts) >= LOGIN_MAX_FAILURES


def _record_login_failure(ip):
    now = time.monotonic()
    cutoff = now - LOGIN_WINDOW_SECONDS
    with _login_lock:
        attempts = [t for t in _login_failures.get(ip, []) if t > cutoff]
        attempts.append(now)
        _login_failures[ip] = attempts


def _clear_login_failures(ip):
    with _login_lock:
        _login_failures.pop(ip, None)


def _ensure_csrf_token():
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_hex(16)
        session["csrf_token"] = token
    return token


def _verify_csrf():
    expected = session.get("csrf_token", "")
    provided = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
    return bool(expected and provided and secrets.compare_digest(expected, provided))


def _format_age(iso_ts):
    if not iso_ts:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        delta = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
        mins, secs = divmod(delta, 60)
        hours, mins = divmod(mins, 60)
        if hours:
            return f"{hours}h {mins}m"
        if mins:
            return f"{mins}m {secs}s"
        return f"{secs}s"
    except Exception:
        return "—"


def _get_cached_quotas(gcloud_client, project_id, region):
    key = (project_id, region)
    now = time.monotonic()
    with _quota_lock:
        cached = _quota_cache.get(key)
        if cached and cached[0] > now:
            return cached[1]
    quotas = gcloud_client.get_project_quotas(project_id=project_id, region=region)
    with _quota_lock:
        _quota_cache[key] = (now + QUOTA_CACHE_TTL, quotas)
    return quotas


def _fetch_pool_telemetry(gcloud_client, pool):
    """Fetch quotas and live runner instances for one pool without raising."""
    quotas = None
    quota_error = None
    try:
        quotas = _get_cached_quotas(gcloud_client, pool.project_id, pool.region)
    except Exception as e:
        quota_error = str(e)

    instances = []
    for zone in pool.zones:
        try:
            zone_vms = gcloud_client.list_runner_instances(project_id=pool.project_id, zone=zone)
            for vm in zone_vms:
                vm["pool_key"] = parse_runner_pool_key(vm["name"]) or pool.key
                vm["age"] = _format_age(vm.get("creation_timestamp"))
                instances.append(vm)
        except Exception as e:
            logger.warning("Admin VM listing failed for %s/%s: %s", pool.project_id, zone, e)

    return pool.key, quotas, quota_error, instances


def _is_routable_template_name(name):
    return name == "dependabot" or name.startswith("gcp-")


def _run_pool_preflight(gcloud_client, project_id, zones, allowed_templates=None):
    """Verify cross-project IAM, quotas, routable regional templates, and zone access for a worker project."""
    raw_allowed = [str(t).strip() for t in (allowed_templates or []) if str(t).strip()]
    normalized_allowed = [] if "*" in raw_allowed else raw_allowed
    probe = PoolConfig(
        key="probe",
        project_id=project_id,
        zones=zones,
        weight=50,
        allowed_templates=normalized_allowed,
    )
    probe.validate()
    region = probe.region

    checks = {}

    try:
        quotas = gcloud_client.get_project_quotas(project_id=project_id, region=region)
        cpu = quotas.get("cpus_all_regions")
        ssd = quotas.get("ssd_total_gb")
        parts = []
        if cpu:
            parts.append(f"{int(cpu[0])}/{int(cpu[1])} vCPU")
        if ssd:
            parts.append(f"{int(ssd[0])}/{int(ssd[1])} GB SSD")
        checks["quotas"] = {"ok": True, "detail": " · ".join(parts) or "OK"}
    except Exception as e:
        checks["quotas"] = {"ok": False, "detail": _safe_error_summary(e)}

    try:
        templates = gcloud_client.list_templates(project_id=project_id, region=region)
        all_base = {re.sub(r"-\d{14,}[a-z0-9]*$", "", t.get("name", "")) for t in templates if t.get("name")}
        tpl_names = sorted(n for n in all_base if _is_routable_template_name(n))
        if not tpl_names:
            checks["templates"] = {
                "ok": False,
                "templates": [],
                "detail": f"No routable gcp-* templates found in {region}",
            }
        elif normalized_allowed:
            tpl_norm_set = {sanitize_label_value(n) for n in tpl_names}
            missing = [t for t in normalized_allowed if sanitize_label_value(t) not in tpl_norm_set]
            if missing:
                checks["templates"] = {
                    "ok": False,
                    "templates": tpl_names,
                    "detail": f"Missing allowed templates: {', '.join(missing)} (found: {', '.join(tpl_names)})",
                }
            else:
                checks["templates"] = {"ok": True, "templates": tpl_names, "detail": ", ".join(tpl_names)}
        else:
            checks["templates"] = {"ok": True, "templates": tpl_names, "detail": ", ".join(tpl_names)}
    except Exception as e:
        checks["templates"] = {"ok": False, "templates": [], "detail": _safe_error_summary(e)}

    try:
        for z in zones:
            gcloud_client.list_runner_instances(project_id=project_id, zone=z)
        checks["zones"] = {"ok": True, "detail": ", ".join(zones)}
    except Exception as e:
        checks["zones"] = {"ok": False, "detail": _safe_error_summary(e)}

    all_ok = all(item["ok"] for item in checks.values())
    return {"ok": all_ok, "region": region, "checks": checks}


def _get_cached_analytics_summary(force=False):
    """Fetch Firestore analytics summary with 120s cache so 10s polling preserves free-tier reads."""
    now = time.monotonic()
    if not force:
        with _analytics_lock:
            if _analytics_cache["expires_at"] > now:
                return _analytics_cache["summary"], _analytics_cache["error"]

    summary = None
    error = None
    try:
        summary = AnalyticsService().get_summary(limit=50)
    except Exception as e:
        error = _safe_error_summary(e)

    with _analytics_lock:
        _analytics_cache["expires_at"] = now + ANALYTICS_CACHE_TTL
        _analytics_cache["summary"] = summary
        _analytics_cache["error"] = error
    return summary, error


def _build_dashboard_state(force_analytics=False):
    """Gather pools, live quotas, active VMs, pending count, and optional analytics."""
    store = PoolStore()
    gcloud_client = GCloudClient()
    config_doc, generation = store.load_config(bypass_cache=True)
    pools = [PoolConfig.from_dict(item) for item in config_doc.get("pools") or []]
    analytics_enabled = bool(config_doc.get("analytics_firestore_enabled", False))
    pending_doc, _ = store.load_pending()
    pending_count = len(pending_doc.get("inflight_ops") or []) + len(pending_doc.get("queued_retries") or [])

    pool_rows = []
    all_instances = []
    telemetry = {}

    if pools:
        with ThreadPoolExecutor(max_workers=min(6, len(pools))) as executor:
            futures = [executor.submit(_fetch_pool_telemetry, gcloud_client, p) for p in pools]
            for fut in futures:
                key, quotas, quota_error, instances = fut.result()
                telemetry[key] = (quotas, quota_error, instances)
                all_instances.extend(instances)

    for pool in pools:
        quotas, quota_error, instances = telemetry.get(pool.key, (None, None, []))
        cooldown_rem, cooldown_reason = get_pool_cooldown_remaining(pool)
        if pool.archived:
            state_code = "archived"
            state_label_en = translate("en", "pool.state.archived")
            state_label_zh = translate("zh", "pool.state.archived")
            state_class = "state-archived"
        elif not pool.enabled:
            state_code = "paused"
            state_label_en = translate("en", "pool.state.paused")
            state_label_zh = translate("zh", "pool.state.paused")
            state_class = "state-paused"
        elif cooldown_rem > 0:
            state_code = "cooldown"
            state_label_en = translate("en", "pool.state.cooldown", sec=cooldown_rem)
            state_label_zh = translate("zh", "pool.state.cooldown", sec=cooldown_rem)
            state_class = "state-cooldown"
        elif pool.weight == 0:
            state_code = "standby"
            state_label_en = translate("en", "pool.state.standby")
            state_label_zh = translate("zh", "pool.state.standby")
            state_class = "state-standby"
        else:
            state_code = "active"
            state_label_en = translate("en", "pool.state.active")
            state_label_zh = translate("zh", "pool.state.active")
            state_class = "state-active"

        cpu_pair = (quotas or {}).get("cpus_all_regions")
        ssd_pair = (quotas or {}).get("ssd_total_gb")
        pool_rows.append(
            {
                "pool": pool,
                "cpu_text": f"{int(cpu_pair[0])} / {int(cpu_pair[1])}" if cpu_pair else "—",
                "ssd_text": f"{int(ssd_pair[0])} / {int(ssd_pair[1])}" if ssd_pair else "—",
                "vm_count": len(instances),
                "state_code": state_code,
                "state_label": state_label_en,
                "state_label_en": state_label_en,
                "state_label_zh": state_label_zh,
                "state_class": state_class,
                "quota_error": quota_error,
                "cooldown_rem": cooldown_rem,
                "cooldown_reason": cooldown_reason,
            }
        )

    analytics_summary = None
    analytics_error = None
    if analytics_enabled:
        analytics_summary, analytics_error = _get_cached_analytics_summary(force=force_analytics)

    return {
        "generation": generation,
        "is_persistent": store.is_persistent,
        "pool_rows": pool_rows,
        "instances": all_instances,
        "active_count": len(all_instances),
        "pending_count": pending_count,
        "analytics_enabled": analytics_enabled,
        "analytics_summary": analytics_summary,
        "analytics_error": analytics_error,
        "server_time": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


@admin_bp.before_request
def require_admin_auth():
    """Enforce session authentication and CSRF on all /admin routes except login."""
    if request.endpoint == "admin.login":
        return None
    is_json_route = request.endpoint in ("admin.api_state", "admin.preflight_pool", "admin.create_app_manifest")
    if _get_configured_admin_password() is None:
        return (jsonify({"error": "Admin locked"}), 403) if is_json_route else redirect(url_for("admin.login"))
    if not session.get("admin_authed"):
        return (jsonify({"error": "Unauthorized"}), 401) if is_json_route else redirect(url_for("admin.login"))
    if request.method == "POST" and not _verify_csrf():
        return (jsonify({"error": "Invalid CSRF token"}), 403) if is_json_route else ("Invalid CSRF token", 403)
    g.admin_request_authorized = True
    return None


def _session_refresh_interval_seconds():
    """Return the renewal throttle: 15 minutes or half the session lifetime, whichever is shorter."""
    lifetime_seconds = current_app.permanent_session_lifetime.total_seconds()
    return min(SESSION_REFRESH_INTERVAL_SECONDS, max(1.0, lifetime_seconds / 2.0))


@admin_bp.after_request
def refresh_admin_session(response):
    """Slide the admin session expiry at most once per refresh interval.

    SESSION_REFRESH_EACH_REQUEST stays disabled so routine polling does not
    rewrite the whole signed session cookie on every request. Updating the
    renewal timestamp makes Flask re-issue the cookie with a fresh expiry and
    signature timestamp, keeping an active dashboard tab signed in.
    """
    if not g.get("admin_request_authorized", False) or not session.get("admin_authed"):
        return response
    now = int(time.time())
    last_refreshed = int(session.get("session_refreshed_at") or 0)
    if now - last_refreshed >= _session_refresh_interval_seconds():
        session["session_refreshed_at"] = now
    return response


@admin_bp.route("/login", methods=["GET", "POST"])
def login():
    configured_pw = _get_configured_admin_password()
    locked = configured_pw is None
    lang = _get_lang()

    if request.method == "POST":
        if locked:
            return render_template(
                "admin_login.html", locked=True, error=None, error_key=None, **_i18n_context(lang, login_only=True)
            ), 403
        ip = _client_ip()
        if _is_rate_limited(ip):
            err_key = "login.too_many_attempts"
            return render_template(
                "admin_login.html",
                locked=False,
                error=translate(lang, err_key),
                error_key=err_key,
                **_i18n_context(lang, login_only=True),
            ), 429
        provided = request.form.get("password", "")
        if secrets.compare_digest(provided, configured_pw):
            _clear_login_failures(ip)
            session.clear()
            session.permanent = True
            session["admin_authed"] = True
            session["csrf_token"] = secrets.token_hex(16)
            session["session_refreshed_at"] = int(time.time())
            return redirect(url_for("admin.dashboard"))
        _record_login_failure(ip)
        err_key = "login.invalid_password"
        return render_template(
            "admin_login.html",
            locked=False,
            error=translate(lang, err_key),
            error_key=err_key,
            **_i18n_context(lang, login_only=True),
        ), 401

    if not locked and session.get("admin_authed"):
        return redirect(url_for("admin.dashboard"))
    return render_template(
        "admin_login.html", locked=locked, error=None, error_key=None, **_i18n_context(lang, login_only=True)
    )


@admin_bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("admin.login"))


def _public_base_url():
    """Return canonical public base URL (preferring PUBLIC_BASE_URL, then X-Forwarded-Host / request host)."""
    configured = (os.environ.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if configured.startswith("https://") or configured.startswith("http://"):
        return configured

    fwd_host = (request.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
    if fwd_host:
        proto = (request.headers.get("X-Forwarded-Proto") or "https").split(",")[0].strip()
        base = f"{proto}://{fwd_host}".rstrip("/")
    else:
        base = request.url_root.rstrip("/")

    if not _is_loopback_base_url(base) and base.startswith("http://"):
        base = base.replace("http://", "https://", 1)
    return base


def _is_loopback_base_url(url):
    """Return True if url points at localhost / 127.0.0.1 / ::1."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host in ("localhost", "127.0.0.1", "::1")


@admin_bp.route("/", methods=["GET"])
def dashboard():
    lang = _get_lang()
    state = _build_dashboard_state()
    cp_project, cp_region, cp_sa = _get_control_plane_identity()
    firestore_setup_cmd = AnalyticsService(project_id=cp_project, region=cp_region).setup_command(
        service_account_email=cp_sa
    )
    try:
        github_apps = list_public_apps_metadata(base_url=_public_base_url())
    except Exception as e:
        logger.warning("Failed to load GitHub Apps metadata: %s", e)
        github_apps = []

    return render_template(
        "admin.html",
        csrf_token=_ensure_csrf_token(),
        control_plane_project=cp_project,
        control_plane_region=cp_region,
        control_plane_sa=cp_sa,
        firestore_setup_cmd=firestore_setup_cmd,
        github_apps=github_apps,
        can_manage_apps=can_manage_github_apps(),
        sanitize_job_url=sanitize_github_job_url,
        **_i18n_context(lang),
        **state,
    )


@admin_bp.route("/api/state", methods=["GET"])
def api_state():
    """Lightweight JSON snapshot for background auto-refresh without wiping form inputs."""
    lang = _get_lang()
    force_analytics = request.args.get("force") == "1"
    state = _build_dashboard_state(force_analytics=force_analytics)
    pools_json = [
        {
            "key": r["pool"].key,
            "project_id": r["pool"].project_id,
            "zones": list(r["pool"].zones),
            "allowed_templates": list(r["pool"].allowed_templates),
            "weight": r["pool"].weight,
            "enabled": r["pool"].enabled,
            "archived": r["pool"].archived,
            "cpu_text": r["cpu_text"],
            "ssd_text": r["ssd_text"],
            "vm_count": r["vm_count"],
            "state_code": r["state_code"],
            "cooldown_rem": r["cooldown_rem"],
            "state_label": translate(
                lang, f"pool.state.{r['state_code']}", sec=r["cooldown_rem"]
            ),
            "state_label_en": r["state_label_en"],
            "state_label_zh": r["state_label_zh"],
            "state_class": r["state_class"],
            "quota_error": r["quota_error"],
        }
        for r in state["pool_rows"]
    ]
    instances_json = [
        {
            "name": vm.get("name", ""),
            "pool_key": vm.get("pool_key", ""),
            "zone": vm.get("zone", ""),
            "template": (vm.get("labels") or {}).get("gha-runner", "—"),
            "repo": (
                f"{(vm.get('labels') or {}).get('gha-owner', '')}/{(vm.get('labels') or {}).get('gha-repo', '—')}"
                if (vm.get("labels") or {}).get("gha-owner")
                else (vm.get("labels") or {}).get("gha-repo", "—")
            ),
            "app": (vm.get("labels") or {}).get("gha-app", "default"),
            "status": vm.get("status", "RUNNING"),
            "age": vm.get("age", "—"),
        }
        for vm in state["instances"]
    ]
    try:
        github_apps = list_public_apps_metadata(base_url=_public_base_url())
    except Exception:
        github_apps = []

    return jsonify(
        {
            "generation": str(state["generation"]),
            "active_count": state["active_count"],
            "pending_count": state["pending_count"],
            "analytics_enabled": state["analytics_enabled"],
            "pools": pools_json,
            "github_apps": github_apps,
            "instances": instances_json,
            "analytics_summary": state["analytics_summary"],
            "analytics_error": state["analytics_error"],
            "server_time": state["server_time"],
        }
    )


@admin_bp.route("/pools/preflight", methods=["POST"])
def preflight_pool():
    """Pre-flight verification of cross-project IAM, quotas, templates, and zones before adding a pool."""
    data = request.get_json(silent=True) or request.form
    project_id = (data.get("project_id") or "").strip()
    zones_raw = data.get("zones") or ""
    templates_raw = data.get("allowed_templates") or data.get("templates") or ""
    if isinstance(zones_raw, list):
        zones = [str(z).strip() for z in zones_raw if str(z).strip()]
    else:
        zones = [z.strip() for z in str(zones_raw).split(",") if z.strip()]
    if isinstance(templates_raw, list):
        allowed_templates = [str(t).strip() for t in templates_raw if str(t).strip()]
    else:
        allowed_templates = [t.strip() for t in str(templates_raw).split(",") if t.strip()]

    try:
        result = _run_pool_preflight(
            GCloudClient(),
            project_id=project_id,
            zones=zones,
            allowed_templates=allowed_templates,
        )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e), "checks": {}}), 400


@admin_bp.route("/pools/add", methods=["POST"])
def add_pool():
    """Add a new worker pool, automatically pausing it if preflight checks do not pass yet."""
    store = PoolStore()
    if not store.is_persistent:
        _flash_lang("flash.need_bucket_pools", "warning")
        return redirect(url_for("admin.dashboard"))

    try:
        doc, gen = store.load_config(bypass_cache=True)
        new_key = (request.form.get("new_key") or "").strip().lower()
        new_project = (request.form.get("new_project_id") or "").strip()
        new_zones = [z.strip() for z in (request.form.get("new_zones") or "").split(",") if z.strip()]
        new_templates = [t.strip() for t in (request.form.get("new_templates") or "").split(",") if t.strip()]
        new_weight = int((request.form.get("new_weight") or "50").strip())

        candidate = PoolConfig.from_dict(
            {
                "key": new_key,
                "project_id": new_project,
                "zones": new_zones,
                "weight": new_weight,
                "enabled": True,
                "archived": False,
                "allowed_templates": new_templates,
            }
        )

        preflight = _run_pool_preflight(
            GCloudClient(),
            candidate.project_id,
            candidate.zones,
            allowed_templates=candidate.allowed_templates,
        )
        candidate.enabled = bool(preflight["ok"])

        pools = list(doc.get("pools") or [])
        pools.append(candidate.to_dict())
        doc["pools"] = pools
        store.save_config(doc, expected_generation=gen)

        if preflight["ok"]:
            _flash_lang("flash.pool_added_active", "success", key=candidate.key, project=candidate.project_id)
        else:
            failed = [
                f"{name}: {info['detail']}"
                for name, info in preflight["checks"].items()
                if not info["ok"]
            ]
            _flash_lang("flash.pool_added_paused", "warning", key=candidate.key, failed="; ".join(failed))
    except Exception as e:
        _flash_lang("flash.pool_add_failed", "error", error=_safe_error_summary(e))
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/pools/save", methods=["POST"])
def save_pools():
    store = PoolStore()
    lang = _get_lang()
    if not store.is_persistent:
        flash(translate(lang, "flash.need_bucket_pools"), "warning")
        return redirect(url_for("admin.dashboard"))

    try:
        doc, gen = store.load_config(bypass_cache=True)
        submitted_gen = (request.form.get("expected_generation") or "").strip()
        if submitted_gen and submitted_gen != str(gen):
            flash(translate(lang, "flash.stale_generation"), "warning")
            return redirect(url_for("admin.dashboard"))

        inflight_ops = None
        gcloud_for_check = None

        updated_pools = []
        for item in doc.get("pools") or []:
            key = item["key"]
            old_zones = list(item.get("zones") or [])
            weight_raw = request.form.get(f"weight_{key}")
            zones_raw = request.form.get(f"zones_{key}")
            templates_raw = request.form.get(f"templates_{key}")
            if weight_raw is not None:
                item["weight"] = int(weight_raw)
            if zones_raw is not None:
                new_zones = [z.strip() for z in zones_raw.split(",") if z.strip()]
                removed_zones = [z for z in old_zones if z not in new_zones]
                if removed_zones:
                    if inflight_ops is None:
                        pending_doc, _ = store.load_pending()
                        inflight_ops = pending_doc.get("inflight_ops") or []
                    blocked_zones = []
                    for zone in removed_zones:
                        has_inflight = any(
                            (op.get("pool_key") == key or op.get("project_id") == item.get("project_id"))
                            and op.get("zone") == zone
                            for op in inflight_ops
                        )
                        if has_inflight:
                            blocked_zones.append(zone)
                            continue
                        if gcloud_for_check is None:
                            gcloud_for_check = GCloudClient()
                        try:
                            live_vms = gcloud_for_check.list_runner_instances(
                                project_id=item["project_id"], zone=zone
                            )
                        except Exception as list_err:
                            raise RuntimeError(
                                f"Cannot verify active VMs in removed zone {zone}: {list_err}"
                            ) from list_err
                        if live_vms:
                            blocked_zones.append(zone)
                    if blocked_zones:
                        raise ValueError(
                            f"Cannot remove zone(s) with active runner VMs or pending operations: {', '.join(blocked_zones)}"
                        )
                item["zones"] = new_zones
            if templates_raw is not None:
                item["allowed_templates"] = [t.strip() for t in templates_raw.split(",") if t.strip()]
            updated_pools.append(item)

        new_key = (request.form.get("new_key") or "").strip().lower()
        new_project = (request.form.get("new_project_id") or "").strip()
        if new_key or new_project:
            new_zones = [z.strip() for z in (request.form.get("new_zones") or "").split(",") if z.strip()]
            new_templates = [
                t.strip() for t in (request.form.get("new_templates") or "").split(",") if t.strip()
            ]
            new_weight = int((request.form.get("new_weight") or "50").strip())
            candidate = PoolConfig.from_dict(
                {
                    "key": new_key,
                    "project_id": new_project,
                    "zones": new_zones,
                    "weight": new_weight,
                    "enabled": True,
                    "archived": False,
                    "allowed_templates": new_templates,
                }
            )
            preflight = _run_pool_preflight(
                GCloudClient(),
                candidate.project_id,
                candidate.zones,
                allowed_templates=candidate.allowed_templates,
            )
            candidate.enabled = bool(preflight["ok"])
            updated_pools.append(candidate.to_dict())

        doc["pools"] = updated_pools
        store.save_config(doc, expected_generation=gen)
        _flash_lang("flash.saved", "success")
    except Exception as e:
        _flash_lang("flash.save_failed", "error", error=_safe_error_summary(e))
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/pools/<key>/toggle", methods=["POST"])
def toggle_pool(key):
    store = PoolStore()
    try:
        doc, gen = store.load_config(bypass_cache=True)
        matched = False
        for item in doc.get("pools") or []:
            if item.get("key") == key:
                matched = True
                if item.get("archived"):
                    item["archived"] = False
                    item["enabled"] = True
                else:
                    item["enabled"] = not bool(item.get("enabled", True))
                break
        if not matched:
            _flash_lang("flash.pool_not_found", "error", key=key)
        else:
            store.save_config(doc, expected_generation=gen)
            _flash_lang("flash.updated_pool", "success", key=key)
    except Exception as e:
        _flash_lang("flash.toggle_failed", "error", error=str(e))
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/pools/<key>/remove", methods=["POST"])
def remove_pool(key):
    store = PoolStore()
    lang = _get_lang()
    gcloud_client = GCloudClient()
    try:
        doc, gen = store.load_config(bypass_cache=True)
    except Exception as e:
        _flash_lang("flash.remove_failed", "error", error=str(e))
        return redirect(url_for("admin.dashboard"))

    raw_pool = next((item for item in (doc.get("pools") or []) if item.get("key") == key), None)
    if not raw_pool:
        _flash_lang("flash.pool_not_found", "error", key=key)
        return redirect(url_for("admin.dashboard"))
    pool = PoolConfig.from_dict(raw_pool)

    active_vms = 0
    for zone in pool.zones:
        try:
            active_vms += len(gcloud_client.list_runner_instances(project_id=pool.project_id, zone=zone))
        except Exception:
            active_vms += 1

    try:
        pending_doc, _ = store.load_pending()
        has_pending = any(
            op.get("pool_key") == key or op.get("project_id") == pool.project_id
            for op in (pending_doc.get("inflight_ops") or [])
        )
    except Exception:
        has_pending = True

    try:
        action = store.remove_or_archive_pool(
            key,
            active_vm_count=active_vms,
            has_pending=has_pending,
            expected_generation=gen,
        )
        action_label = translate(lang, f"action.{action}") if action in ("removed", "archived") else action
        flash(translate(lang, "flash.pool_removed_action", key=key, action=action_label), "success")
    except Exception as e:
        _flash_lang("flash.remove_failed", "error", error=str(e))
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/pools/<key>/check", methods=["POST"])
def check_pool(key):
    store = PoolStore()
    pool = store.get_pool(key, bypass_cache=True)
    if not pool:
        _flash_lang("flash.pool_not_found", "error", key=key)
        return redirect(url_for("admin.dashboard"))

    try:
        result = _run_pool_preflight(
            GCloudClient(),
            project_id=pool.project_id,
            zones=pool.zones,
            allowed_templates=pool.allowed_templates,
        )
        if result["ok"]:
            q = result["checks"]["quotas"]["detail"]
            t = result["checks"]["templates"]["detail"]
            _flash_lang("flash.pool_check_ok", "success", key=key, quotas=q, templates=t)
        else:
            failed = [f"{name}: {info['detail']}" for name, info in result["checks"].items() if not info["ok"]]
            _flash_lang("flash.pool_check_fail", "error", key=key, detail="; ".join(failed))
    except Exception as e:
        _flash_lang("flash.pool_check_fail", "error", key=key, detail=_safe_error_summary(e))
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/instances/delete", methods=["POST"])
def delete_instance():
    lang = _get_lang()
    pool_key = (request.form.get("pool_key") or "").strip()
    zone = (request.form.get("zone") or "").strip()
    instance_name = (request.form.get("instance_name") or "").strip()

    if not _RUNNER_NAME_RE.match(instance_name):
        flash(translate(lang, "flash.invalid_instance"), "error")
        return redirect(url_for("admin.dashboard"))

    store = PoolStore()
    pool = store.get_pool(pool_key, bypass_cache=True)
    if not pool or zone not in pool.zones:
        flash(translate(lang, "flash.unknown_pool_zone"), "error")
        return redirect(url_for("admin.dashboard"))

    try:
        GCloudClient().delete_runner_instance(
            instance_name,
            delivery_id="admin-delete",
            project_id=pool.project_id,
            zone=zone,
            ignore_not_found=True,
        )
        flash(translate(lang, "flash.deleted_instance", name=instance_name), "success")
    except Exception as e:
        _flash_lang("flash.delete_failed", "error", error=str(e))
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/reconcile", methods=["POST"])
def trigger_reconcile():
    lang = _get_lang()
    try:
        created = WebhookService().reconcile_queued_jobs(
            force_sweep=True, max_duration_seconds=25.0, interactive=True
        )
        flash(translate(lang, "flash.reconcile_spawned", count=len(created)), "success")
    except Exception as e:
        _flash_lang("flash.reconcile_failed", "error", error=str(e))
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/analytics/toggle", methods=["POST"])
def toggle_analytics():
    store = PoolStore()
    lang = _get_lang()
    if not store.is_persistent:
        flash(translate(lang, "flash.need_bucket_analytics"), "warning")
        return redirect(url_for("admin.dashboard"))

    doc, gen = store.load_config(bypass_cache=True)
    current = bool(doc.get("analytics_firestore_enabled", False))
    if not current:
        cp_project, cp_region, cp_sa = _get_control_plane_identity()
        ok, msg = AnalyticsService(project_id=cp_project, region=cp_region).probe_database(
            service_account_email=cp_sa
        )
        if not ok:
            flash(msg, "warning")
            return redirect(url_for("admin.dashboard"))
        doc["analytics_firestore_enabled"] = True
        store.save_config(doc, expected_generation=gen)
        _invalidate_analytics_cache()
        flash(translate(lang, "flash.analytics_enabled"), "success")
    else:
        doc["analytics_firestore_enabled"] = False
        store.save_config(doc, expected_generation=gen)
        _invalidate_analytics_cache()
        flash(translate(lang, "flash.analytics_disabled"), "success")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/apps/<app_key>/check", methods=["POST"])
def check_github_app(app_key):
    """Verify GitHub App credentials (and auto-discover installation_id if newly installed)."""
    app_cfg = get_app_by_key(app_key, bypass_cache=True)
    if not app_cfg:
        _flash_lang("flash.app_not_found", "error", key=app_key)
        return redirect(url_for("admin.dashboard"))

    try:
        gh = build_github_client(app_cfg)
        installation_id = app_cfg.installation_id
        if not installation_id:
            resp = requests.get("https://api.github.com/app/installations", headers=gh._app_jwt_headers(), timeout=15)
            resp.raise_for_status()
            installs = resp.json() or []
            if len(installs) == 1:
                installation_id = str(installs[0]["id"])
                if can_manage_github_apps():
                    upsert_github_app_in_secret({"key": app_key, "installation_id": installation_id})
                gh.installation_id = installation_id
            else:
                install_hint = ""
                if len(installs) == 0:
                    app_resp = requests.get("https://api.github.com/app", headers=gh._app_jwt_headers(), timeout=15)
                    if app_resp.status_code == 200:
                        html_url = (app_resp.json() or {}).get("html_url", "")
                        if html_url:
                            install_hint = f" · {html_url}/installations/new"
                _flash_lang(
                    "flash.app_waiting_install",
                    "warning",
                    key=app_key,
                    count=len(installs),
                    hint=install_hint,
                )
                return redirect(url_for("admin.dashboard"))

        gh.get_installation_access_token()
        _flash_lang(
            "flash.app_check_ok",
            "success",
            key=app_key,
            app_id=app_cfg.app_id,
            installation_id=installation_id,
        )
    except Exception as e:
        _flash_lang("flash.app_check_fail", "error", key=app_key, error=_safe_error_summary(e))
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/apps/<app_key>/remove", methods=["POST"])
def remove_github_app(app_key):
    """Remove a GitHub App entry from Secret Manager (refusing if pending ops or last App)."""
    lang = _get_lang()
    if not can_manage_github_apps():
        flash(translate(lang, "flash.need_apps_secret"), "warning")
        return redirect(url_for("admin.dashboard"))

    store = PoolStore()
    try:
        pending_doc, _ = store.load_pending()
    except Exception as e:
        _flash_lang("flash.app_remove_failed", "error", error=_safe_error_summary(e))
        return redirect(url_for("admin.dashboard"))

    in_use = any(op.get("app_key") == app_key for op in (pending_doc.get("inflight_ops") or [])) or any(
        r.get("app_key") == app_key for r in (pending_doc.get("queued_retries") or [])
    )
    if in_use:
        flash(translate(lang, "flash.app_pending_block", key=app_key), "warning")
        return redirect(url_for("admin.dashboard"))

    target_app_label = sanitize_label_value(app_key)
    gcloud_client = GCloudClient()
    targets = []
    seen_targets = set()
    try:
        pools = store.get_pools(include_archived=True, bypass_cache=True)
    except Exception as e:
        _flash_lang("flash.app_remove_failed", "error", error=_safe_error_summary(e))
        return redirect(url_for("admin.dashboard"))

    for pool in pools:
        for zone in pool.zones:
            pair = (pool.project_id, zone)
            if pair not in seen_targets:
                seen_targets.add(pair)
                targets.append(pair)
    if not targets and getattr(gcloud_client, "project_id", None) and getattr(gcloud_client, "zone", None):
        targets.append((gcloud_client.project_id, gcloud_client.zone))

    for proj_id, zone in targets:
        try:
            instances = gcloud_client.list_runner_instances(project_id=proj_id, zone=zone)
        except Exception as e:
            _flash_lang("flash.app_remove_failed", "error", error=_safe_error_summary(e))
            return redirect(url_for("admin.dashboard"))
        if any((inst.get("labels") or {}).get("gha-app") == target_app_label for inst in instances):
            flash(translate(lang, "flash.app_active_vms_block", key=app_key), "warning")
            return redirect(url_for("admin.dashboard"))

    try:
        remove_github_app_from_secret(app_key)
        flash(translate(lang, "flash.removed_app", key=app_key), "success")
    except Exception as e:
        _flash_lang("flash.app_remove_failed", "error", error=_safe_error_summary(e))
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/apps/manifest", methods=["POST"])
def create_app_manifest():
    """Generate a GitHub App Manifest for zero-code web onboarding of a new org or personal account."""
    lang = _get_lang()
    if not can_manage_github_apps():
        return jsonify({"error": translate(lang, "manifest.err_disabled")}), 400

    data = request.get_json(silent=True) or request.form
    app_key = (data.get("app_key") or "").strip().lower()
    target_type = (data.get("target_type") or "org").strip().lower()
    org_name = (data.get("org_name") or "").strip() if target_type == "org" else ""

    if not _APP_KEY_RE.match(app_key):
        return jsonify({"error": translate(lang, "manifest.err_key")}), 400
    if any(a.key == app_key for a in load_github_apps(bypass_cache=True)):
        return jsonify({"error": translate(lang, "manifest.err_exists", key=app_key)}), 400

    state_nonce = secrets.token_hex(16)
    if target_type == "org":
        if not _ORG_NAME_RE.match(org_name):
            return jsonify({"error": translate(lang, "manifest.err_org")}), 400
        action_url = f"https://github.com/organizations/{org_name}/settings/apps/new?state={state_nonce}"
    elif target_type == "user":
        action_url = f"https://github.com/settings/apps/new?state={state_nonce}"
    else:
        return jsonify({"error": translate(lang, "manifest.err_target")}), 400

    base_url = _public_base_url()
    if _is_loopback_base_url(base_url):
        return jsonify({"error": translate(lang, "manifest.err_loopback")}), 400

    session["pending_gh_app"] = {
        "key": app_key,
        "state": state_nonce,
        "intended_org": org_name,
        "ts": time.time(),
    }

    app_name = f"GCP Runner {org_name or app_key}"[:34]
    manifest = {
        "name": app_name,
        "description": f"Ephemeral GCP GitHub Actions Runner control plane ({app_key})",
        "url": base_url,
        "hook_attributes": {"url": f"{base_url}/webhook/{app_key}", "active": True},
        "redirect_url": f"{base_url}/admin/apps/callback",
        "setup_url": f"{base_url}/admin/apps/complete",
        "public": False,
        "default_permissions": {
            "administration": "write",
            "organization_self_hosted_runners": "write",
            "actions": "read",
        },
        "default_events": ["workflow_job"],
    }
    return jsonify({"github_action_url": action_url, "manifest": json.dumps(manifest)}), 200


@admin_bp.route("/apps/callback", methods=["GET"])
def github_app_callback():
    """Exchange GitHub App Manifest code, persist credentials to Secret Manager, and redirect to install."""
    if not can_manage_github_apps():
        _flash_lang("flash.need_apps_secret", "warning")
        return redirect(url_for("admin.dashboard"))

    code = (request.args.get("code") or "").strip()
    state_param = (request.args.get("state") or "").strip()
    pending = session.get("pending_gh_app")

    if (
        not code
        or not isinstance(pending, dict)
        or not state_param
        or not secrets.compare_digest(state_param, str(pending.get("state", "")))
        or (time.time() - float(pending.get("ts", 0))) > MANIFEST_STATE_TTL
    ):
        _flash_lang("flash.app_callback_invalid", "error")
        return redirect(url_for("admin.dashboard"))

    session.pop("pending_gh_app", None)
    app_key = pending["key"]
    intended_org = str(pending.get("intended_org") or "")
    try:
        cfg = GitHubService.exchange_code(code)
        app_id = str(cfg.get("id") or "").strip()
        pem = cfg.get("pem") or ""
        webhook_secret = str(cfg.get("webhook_secret") or "").strip()
        slug = str(cfg.get("slug") or "").strip()
        if not app_id or not pem or not webhook_secret:
            raise ValueError("Incomplete app manifest response from GitHub")

        upsert_github_app_in_secret(
            {
                "key": app_key,
                "app_id": app_id,
                "installation_id": "",
                "private_key": pem,
                "webhook_secret": webhook_secret,
                "runner_group": "",
            },
            create_only=True,
        )
        session["pending_gh_install"] = {
            "key": app_key,
            "app_id": app_id,
            "intended_org": intended_org,
            "slug": slug,
            "ts": time.time(),
        }
        if slug:
            return redirect(GitHubService.get_installation_url(slug))
        _flash_lang("flash.app_created_sync", "success", key=app_key, app_id=app_id)
    except Exception as e:
        _flash_lang("flash.app_create_failed", "error", error=_safe_error_summary(e))
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/apps/complete", methods=["GET"])
def github_app_complete():
    """Verify installation ownership and intended org via App JWT before binding installation_id."""
    installation_id = (request.args.get("installation_id") or "").strip()
    pending = session.get("pending_gh_install")

    if (
        not installation_id.isdigit()
        or not isinstance(pending, dict)
        or (time.time() - float(pending.get("ts", 0))) > MANIFEST_STATE_TTL
    ):
        _flash_lang("flash.app_install_expired", "warning")
        return redirect(url_for("admin.dashboard"))

    app_key = str(pending.get("key") or "")
    expected_app_id = str(pending.get("app_id") or "")
    intended_org = str(pending.get("intended_org") or "")
    app_cfg = get_app_by_key(app_key, bypass_cache=True)
    if not app_cfg or (expected_app_id and str(app_cfg.app_id) != expected_app_id):
        _flash_lang("flash.app_install_mismatch", "error", key=app_key)
        return redirect(url_for("admin.dashboard"))

    try:
        gh = build_github_client(app_cfg)
        resp = requests.get(
            f"https://api.github.com/app/installations/{installation_id}",
            headers=gh._app_jwt_headers(),
            timeout=15,
        )
        resp.raise_for_status()
        inst = resp.json()
        if str(inst.get("app_id")) != str(app_cfg.app_id):
            raise ValueError("Installation does not belong to this GitHub App")

        account = (inst.get("account") or {}).get("login") or ""
        if intended_org and account.lower() != intended_org.lower():
            raise ValueError(f"Installation account '{account}' does not match expected organization '{intended_org}'")

        upsert_github_app_in_secret({"key": app_key, "installation_id": installation_id})
        session.pop("pending_gh_install", None)
        _flash_lang(
            "flash.app_connected",
            "success",
            key=app_key,
            account=account or app_key,
            installation_id=installation_id,
        )
    except Exception as e:
        _flash_lang(
            "flash.app_bind_failed",
            "error",
            installation_id=installation_id,
            error=_safe_error_summary(e),
        )
    return redirect(url_for("admin.dashboard"))
