"""
Minimalist /admin blueprint for multi-pool management, live diagnostics, and opt-in analytics.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import logging
import os
import re
import secrets
import threading
import time

from flask import (
    Blueprint,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from app.clients.gcloud_client import GCloudClient
from app.services.analytics_service import AnalyticsService
from app.services.pool_service import (
    PoolConfig,
    PoolStore,
    get_pool_cooldown_remaining,
    parse_runner_pool_key,
)
from app.services.webhook_service import WebhookService

logger = logging.getLogger(__name__)

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")

LOGIN_WINDOW_SECONDS = 300.0
LOGIN_MAX_FAILURES = 10
QUOTA_CACHE_TTL = 15.0
_RUNNER_NAME_RE = re.compile(r"^gcp-runner-[a-z0-9-]+$")

_login_lock = threading.Lock()
_login_failures = {}
_quota_lock = threading.Lock()
_quota_cache = {}


def clear_admin_caches():
    """Clear login rate-limit windows and short quota cache (for tests)."""
    with _login_lock:
        _login_failures.clear()
    with _quota_lock:
        _quota_cache.clear()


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
    provided = request.form.get("csrf_token", "")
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


@admin_bp.before_request
def require_admin_auth():
    """Enforce session authentication and CSRF on all /admin routes except login."""
    if request.endpoint == "admin.login":
        return None
    if _get_configured_admin_password() is None:
        return redirect(url_for("admin.login"))
    if not session.get("admin_authed"):
        return redirect(url_for("admin.login"))
    if request.method == "POST" and not _verify_csrf():
        return "Invalid CSRF token", 403
    return None


@admin_bp.route("/login", methods=["GET", "POST"])
def login():
    configured_pw = _get_configured_admin_password()
    locked = configured_pw is None

    if request.method == "POST":
        if locked:
            return render_template("admin_login.html", locked=True, error=None), 403
        ip = _client_ip()
        if _is_rate_limited(ip):
            return render_template("admin_login.html", locked=False, error="Too many attempts"), 429
        provided = request.form.get("password", "")
        if secrets.compare_digest(provided, configured_pw):
            _clear_login_failures(ip)
            session.clear()
            session.permanent = True
            session["admin_authed"] = True
            session["csrf_token"] = secrets.token_hex(16)
            return redirect(url_for("admin.dashboard"))
        _record_login_failure(ip)
        return render_template("admin_login.html", locked=False, error="Invalid password"), 401

    if not locked and session.get("admin_authed"):
        return redirect(url_for("admin.dashboard"))
    return render_template("admin_login.html", locked=locked, error=None)


@admin_bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("admin.login"))


@admin_bp.route("/", methods=["GET"])
def dashboard():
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
            state_label = "Archived"
            state_class = "state-archived"
        elif not pool.enabled:
            state_label = "Paused"
            state_class = "state-paused"
        elif cooldown_rem > 0:
            state_label = f"Cooldown {cooldown_rem}s"
            state_class = "state-cooldown"
        elif pool.weight == 0:
            state_label = "Standby"
            state_class = "state-standby"
        else:
            state_label = "Active"
            state_class = "state-active"

        cpu_pair = (quotas or {}).get("cpus_all_regions")
        ssd_pair = (quotas or {}).get("ssd_total_gb")
        pool_rows.append(
            {
                "pool": pool,
                "cpu_text": f"{int(cpu_pair[0])} / {int(cpu_pair[1])}" if cpu_pair else "—",
                "ssd_text": f"{int(ssd_pair[0])} / {int(ssd_pair[1])}" if ssd_pair else "—",
                "vm_count": len(instances),
                "state_label": state_label,
                "state_class": state_class,
                "quota_error": quota_error,
                "cooldown_reason": cooldown_reason,
            }
        )

    analytics_summary = None
    analytics_error = None
    if analytics_enabled:
        try:
            analytics_summary = AnalyticsService().get_summary(limit=50)
        except Exception as e:
            analytics_error = str(e)

    return render_template(
        "admin.html",
        csrf_token=_ensure_csrf_token(),
        generation=generation,
        is_persistent=store.is_persistent,
        pool_rows=pool_rows,
        instances=all_instances,
        active_count=len(all_instances),
        pending_count=pending_count,
        analytics_enabled=analytics_enabled,
        analytics_summary=analytics_summary,
        analytics_error=analytics_error,
    )


@admin_bp.route("/pools/save", methods=["POST"])
def save_pools():
    store = PoolStore()
    if not store.is_persistent:
        flash("Set POOL_CONFIG_BUCKET to persist pool changes", "warning")
        return redirect(url_for("admin.dashboard"))

    try:
        doc, gen = store.load_config(bypass_cache=True)
        updated_pools = []
        for item in doc.get("pools") or []:
            key = item["key"]
            weight_raw = request.form.get(f"weight_{key}")
            zones_raw = request.form.get(f"zones_{key}")
            templates_raw = request.form.get(f"templates_{key}")
            if weight_raw is not None:
                item["weight"] = int(weight_raw)
            if zones_raw is not None:
                item["zones"] = [z.strip() for z in zones_raw.split(",") if z.strip()]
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
            updated_pools.append(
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

        doc["pools"] = updated_pools
        store.save_config(doc, expected_generation=gen)
        flash("Saved", "success")
    except Exception as e:
        flash(f"Save failed: {e}", "error")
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
            flash(f"Pool '{key}' not found", "error")
        else:
            store.save_config(doc, expected_generation=gen)
            flash(f"Updated {key}", "success")
    except Exception as e:
        flash(f"Toggle failed: {e}", "error")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/pools/<key>/remove", methods=["POST"])
def remove_pool(key):
    store = PoolStore()
    gcloud_client = GCloudClient()
    pool = store.get_pool(key, bypass_cache=True)
    if not pool:
        flash(f"Pool '{key}' not found", "error")
        return redirect(url_for("admin.dashboard"))

    active_vms = 0
    for zone in pool.zones:
        try:
            active_vms += len(gcloud_client.list_runner_instances(project_id=pool.project_id, zone=zone))
        except Exception:
            active_vms += 1

    try:
        action = store.remove_or_archive_pool(key, active_vm_count=active_vms)
        flash(f"{key}: {action}", "success")
    except Exception as e:
        flash(f"Remove failed: {e}", "error")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/pools/<key>/check", methods=["POST"])
def check_pool(key):
    store = PoolStore()
    pool = store.get_pool(key, bypass_cache=True)
    if not pool:
        flash(f"Pool '{key}' not found", "error")
        return redirect(url_for("admin.dashboard"))

    gcloud_client = GCloudClient()
    try:
        quotas = gcloud_client.get_project_quotas(project_id=pool.project_id, region=pool.region)
        templates = gcloud_client.list_templates(project_id=pool.project_id, region=pool.region)
        for zone in pool.zones:
            gcloud_client.list_runner_instances(project_id=pool.project_id, zone=zone)
        tpl_names = sorted({re.sub(r"-\d{14,}[a-z0-9]*$", "", t.get("name", "")) for t in templates if t.get("name")})
        cpu = quotas.get("cpus_all_regions")
        cpu_str = f"{int(cpu[0])}/{int(cpu[1])} vCPU" if cpu else "quota ok"
        flash(f"{key} OK · {cpu_str} · {', '.join(tpl_names) or 'no templates'}", "success")
    except Exception as e:
        flash(f"{key} FAIL · {e}", "error")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/instances/delete", methods=["POST"])
def delete_instance():
    pool_key = (request.form.get("pool_key") or "").strip()
    zone = (request.form.get("zone") or "").strip()
    instance_name = (request.form.get("instance_name") or "").strip()

    if not _RUNNER_NAME_RE.match(instance_name):
        flash("Invalid instance name", "error")
        return redirect(url_for("admin.dashboard"))

    store = PoolStore()
    pool = store.get_pool(pool_key, bypass_cache=True)
    if not pool or zone not in pool.zones:
        flash("Unknown pool or zone", "error")
        return redirect(url_for("admin.dashboard"))

    try:
        GCloudClient().delete_runner_instance(
            instance_name,
            delivery_id="admin-delete",
            project_id=pool.project_id,
            zone=zone,
            ignore_not_found=True,
        )
        flash(f"Deleted {instance_name}", "success")
    except Exception as e:
        flash(f"Delete failed: {e}", "error")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/reconcile", methods=["POST"])
def trigger_reconcile():
    try:
        created = WebhookService().reconcile_queued_jobs(force_sweep=True)
        flash(f"Reconcile spawned {len(created)}", "success")
    except Exception as e:
        flash(f"Reconcile failed: {e}", "error")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/analytics/toggle", methods=["POST"])
def toggle_analytics():
    store = PoolStore()
    if not store.is_persistent:
        flash("Set POOL_CONFIG_BUCKET to toggle analytics", "warning")
        return redirect(url_for("admin.dashboard"))

    doc, gen = store.load_config(bypass_cache=True)
    current = bool(doc.get("analytics_firestore_enabled", False))
    if not current:
        ok, msg = AnalyticsService().probe_database()
        if not ok:
            flash(msg, "warning")
            return redirect(url_for("admin.dashboard"))
        doc["analytics_firestore_enabled"] = True
        store.save_config(doc, expected_generation=gen)
        flash("Analytics enabled", "success")
    else:
        doc["analytics_firestore_enabled"] = False
        store.save_config(doc, expected_generation=gen)
        flash("Analytics disabled", "success")
    return redirect(url_for("admin.dashboard"))
