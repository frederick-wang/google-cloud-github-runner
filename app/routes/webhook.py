"""
Routes for handling GitHub webhooks and reconcile ticks.
"""
import logging
import os
import secrets
from flask import Blueprint, request, jsonify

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


@webhook_bp.route("/reconcile", methods=["POST"])
def reconcile():
    """Cloud Scheduler target: process pending ops/retries, redeliver missed webhooks, and sweep."""
    provided = request.headers.get("X-Reconcile-Token", "")
    expected = os.environ.get("RECONCILE_TOKEN", "")
    if not expected or not secrets.compare_digest(provided, expected):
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
