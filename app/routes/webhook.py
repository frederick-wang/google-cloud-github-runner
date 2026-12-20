"""
Routes for handling GitHub webhooks and reconcile ticks.
"""
import logging
import os
import secrets
from flask import Blueprint, request, jsonify
from google.auth.transport import requests as google_auth_requests
from google.oauth2 import id_token
import requests

from app.services import WebhookService
from app.services.app_registry import (
    is_multi_app_configured,
    resolve_app_for_webhook,
    validate_installation_id,
)
from app.utils.security import verify_github_signature

logger = logging.getLogger(__name__)

webhook_bp = Blueprint("webhook", __name__)


@webhook_bp.route("/webhook", methods=["POST"])
@webhook_bp.route("/webhook/<app_key>", methods=["POST"])
def webhook(app_key=None):
    """Handle incoming GitHub webhook events for single or multi-App configurations."""
    event_type = request.headers.get("X-GitHub-Event")
    delivery_id = request.headers.get("X-GitHub-Delivery")

    if not event_type or not isinstance(event_type, str):
        logger.error("Missing or invalid X-GitHub-Event header")
        return jsonify({"status": "error", "message": "Invalid event type"}), 400

    logger.info("Received webhook event: %s, app_key: %s, delivery_id: %s", event_type, app_key, delivery_id)

    if event_type == "ping":
        return jsonify({"status": "success"}), 200

    signature = request.headers.get("X-Hub-Signature-256")
    app_config = None

    if app_key is None and not is_multi_app_configured():
        if not verify_github_signature(request.data, signature):
            logger.error(
                "GitHub webhook signature not successfully verified! "
                "Ignoring webhook event. delivery_id: %s",
                delivery_id,
            )
            return jsonify({"status": "forbidden", "message": "Invalid signature"}), 403
    else:
        target_id = request.headers.get("X-GitHub-Hook-Installation-Target-ID")
        app_config = resolve_app_for_webhook(
            request.data, signature, app_key_hint=app_key, target_id_header=target_id
        )
        if app_config is None:
            logger.error(
                "GitHub webhook signature verification failed (app_key=%s), delivery_id: %s",
                app_key,
                delivery_id,
            )
            return jsonify({"status": "forbidden", "message": "Invalid signature"}), 403

    try:
        payload = request.json
        if not payload:
            logger.error("Empty or invalid JSON payload, delivery_id: %s", delivery_id)
            return jsonify({"status": "error", "message": "Invalid JSON payload"}), 400
    except Exception as e:
        logger.error("Failed to parse JSON payload: %s, delivery_id: %s", str(e), delivery_id)
        return jsonify({"status": "error", "message": "Invalid JSON"}), 400

    if app_config is not None and not validate_installation_id(app_config, payload):
        logger.error(
            "Webhook installation ID mismatch for app %s, delivery_id: %s",
            app_config.key,
            delivery_id,
        )
        return jsonify({"status": "forbidden", "message": "Installation mismatch"}), 403

    if event_type == "workflow_job":
        return handle_workflow_job_event(payload, delivery_id, app_config=app_config)

    logger.warning("Received unknown event type: %s, delivery_id: %s", event_type, delivery_id)
    return jsonify({"status": "ignored"}), 200


_VALID_OIDC_ISSUERS = frozenset({"https://accounts.google.com", "accounts.google.com"})


def _verify_reconcile_request():
    """Authorize POST /reconcile via Cloud Scheduler OIDC JWT or optional X-Reconcile-Token fallback."""
    expected_email = (os.environ.get("RECONCILE_OIDC_EMAIL") or "").strip()
    expected_audience = (os.environ.get("RECONCILE_OIDC_AUDIENCE") or "").strip()
    expected_token = (os.environ.get("RECONCILE_TOKEN") or "").strip()

    if bool(expected_email) != bool(expected_audience):
        logger.error(
            "Partial OIDC reconcile configuration: both RECONCILE_OIDC_EMAIL and RECONCILE_OIDC_AUDIENCE must be set"
        )
    elif expected_email and expected_audience:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            bearer_token = auth_header[7:].strip()
            if bearer_token:
                try:
                    with requests.Session() as oidc_session:
                        claims = id_token.verify_oauth2_token(
                            bearer_token,
                            google_auth_requests.Request(session=oidc_session),
                            audience=expected_audience,
                        )
                    issuer = claims.get("iss")
                    email = claims.get("email")
                    email_verified = claims.get("email_verified")
                    if (
                        issuer in _VALID_OIDC_ISSUERS
                        and email_verified is True
                        and isinstance(email, str)
                        and secrets.compare_digest(email.encode("utf-8"), expected_email.encode("utf-8"))
                    ):
                        return True
                    logger.warning(
                        "Rejected /reconcile OIDC token (iss=%r, email=%r, verified=%r)",
                        issuer,
                        email,
                        email_verified,
                    )
                except Exception as e:
                    logger.warning("Rejected invalid /reconcile OIDC token: %s", e)

    if expected_token:
        provided = request.headers.get("X-Reconcile-Token", "")
        if provided and secrets.compare_digest(provided.encode("utf-8"), expected_token.encode("utf-8")):
            return True

    return False


@webhook_bp.route("/reconcile", methods=["POST"])
def reconcile():
    """Cloud Scheduler target: process pending ops/retries, redeliver missed webhooks, and sweep."""
    if not _verify_reconcile_request():
        return jsonify({"status": "forbidden"}), 403
    force_sweep = request.args.get("force_sweep", "").lower() in ("1", "true", "yes")
    try:
        service = WebhookService()
        created = service.reconcile_queued_jobs(force_sweep=force_sweep)
        logger.info("Reconcile created %d runner(s): %s", len(created), created)
        return jsonify({"status": "ok", "created": created}), 200
    except Exception as e:
        logger.error("Reconcile failed: %s", e)
        return jsonify({"status": "error"}), 500


def handle_workflow_job_event(payload, delivery_id=None, app_config=None):
    """Handle workflow_job event."""
    try:
        webhook_service = WebhookService(app_config=app_config) if app_config is not None else WebhookService()
        result = webhook_service.handle_workflow_job(payload, delivery_id=delivery_id)
        logger.info(
            "Webhook processed successfully, action: %s, runner_name: %s, delivery_id: %s",
            result.get("action"),
            result.get("runner_name"),
            delivery_id,
        )
        return (
            jsonify(
                {
                    "status": "success",
                    "action": result.get("action"),
                    "runner_name": result.get("runner_name"),
                }
            ),
            200,
        )
    except ValueError as e:
        logger.error("[Webhook] Validation error: %s, delivery_id: %s", str(e), delivery_id)
        return jsonify({"status": "error", "message": "Invalid payload"}), 400
    except Exception as e:
        logger.error("[Webhook] Error handling webhook: %s, delivery_id: %s", str(e), delivery_id)
        return jsonify({"status": "error", "message": "Internal error"}), 500
