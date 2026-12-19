import base64
import hashlib
import hmac
import json
from unittest.mock import MagicMock, patch

import pytest

from app.clients.gcloud_client import GCloudClient
from app.services.app_registry import (
    can_manage_github_apps,
    invalidate_apps_cache,
    is_multi_app_configured,
    list_public_apps_metadata,
    load_github_apps,
    remove_github_app_from_secret,
    resolve_app_for_webhook,
    upsert_github_app_in_secret,
    validate_installation_id,
)


def _sign(body_bytes, secret):
    return "sha256=" + hmac.new(secret.encode("utf-8"), msg=body_bytes, digestmod=hashlib.sha256).hexdigest()


class TestAppRegistry:
    def test_single_app_fallback(self, monkeypatch):
        monkeypatch.delenv("GITHUB_APPS_JSON", raising=False)
        monkeypatch.setenv("GITHUB_APP_ID", "111")
        monkeypatch.setenv("GITHUB_INSTALLATION_ID", "222")
        monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "sec-default")

        assert is_multi_app_configured() is False
        apps = load_github_apps()
        assert len(apps) == 1
        assert apps[0].key == "default"
        assert apps[0].app_id == "111"

    def test_multi_app_routing_and_secret_isolation(self, monkeypatch):
        apps_cfg = [
            {
                "key": "personal",
                "app_id": "1001",
                "installation_id": "5001",
                "private_key": "PEM1",
                "webhook_secret": "secret-personal",
            },
            {
                "key": "org",
                "app_id": "1002",
                "installation_id": "5002",
                "private_key": "PEM2",
                "webhook_secret": "secret-org",
            },
        ]
        monkeypatch.setenv("GITHUB_APPS_JSON", json.dumps(apps_cfg))
        assert is_multi_app_configured() is True

        body = b'{"action":"queued","installation":{"id":5002}}'
        sig_org = _sign(body, "secret-org")
        sig_personal = _sign(body, "secret-personal")

        # Path hint enforces strict per-app secret isolation.
        assert resolve_app_for_webhook(body, sig_org, app_key_hint="org").key == "org"
        assert resolve_app_for_webhook(body, sig_personal, app_key_hint="org") is None
        assert resolve_app_for_webhook(body, sig_org, app_key_hint="unknown") is None

        # Shared /webhook path uses X-GitHub-Hook-Installation-Target-ID only as hint.
        assert resolve_app_for_webhook(body, sig_org, target_id_header="1002").key == "org"
        assert resolve_app_for_webhook(body, sig_org, target_id_header="1001").key == "org"
        assert resolve_app_for_webhook(body, "sha256=bad", target_id_header="1002") is None

        # Installation ID mismatch is rejected.
        org_cfg = resolve_app_for_webhook(body, sig_org, app_key_hint="org")
        assert validate_installation_id(org_cfg, {"installation": {"id": 5002}}) is True
        assert validate_installation_id(org_cfg, {"installation": {"id": 9999}}) is False

    def test_invalid_multi_app_json_rejected(self, monkeypatch):
        monkeypatch.setenv("GITHUB_APPS_JSON", json.dumps([{"key": "Bad Key!", "app_id": "1"}]))
        with pytest.raises(ValueError, match="Invalid GitHub App key"):
            load_github_apps()

    @patch("app.routes.webhook.WebhookService")
    def test_multi_app_webhook_route_rejects_installation_mismatch(self, mock_service, client, monkeypatch):
        apps_cfg = [
            {
                "key": "org",
                "app_id": "1002",
                "installation_id": "5002",
                "private_key": "PEM2",
                "webhook_secret": "secret-org",
            }
        ]
        monkeypatch.setenv("GITHUB_APPS_JSON", json.dumps(apps_cfg))

        payload = {
            "action": "queued",
            "installation": {"id": 9999},
            "workflow_job": {"labels": ["gcp-mid"]},
            "repository": {"html_url": "https://github.com/org/repo", "full_name": "org/repo"},
        }
        raw = json.dumps(payload).encode("utf-8")
        resp = client.post(
            "/webhook/org",
            data=raw,
            content_type="application/json",
            headers={
                "X-GitHub-Event": "workflow_job",
                "X-Hub-Signature-256": _sign(raw, "secret-org"),
                "X-GitHub-Delivery": "deliv-1",
            },
        )
        assert resp.status_code == 403
        mock_service.assert_not_called()

        # Matching installation ID succeeds and passes app_config to WebhookService.
        payload["installation"]["id"] = 5002
        raw_ok = json.dumps(payload).encode("utf-8")
        mock_service.return_value.handle_workflow_job.return_value = {"action": "created", "runner_name": "r1"}
        resp_ok = client.post(
            "/webhook/org",
            data=raw_ok,
            content_type="application/json",
            headers={
                "X-GitHub-Event": "workflow_job",
                "X-Hub-Signature-256": _sign(raw_ok, "secret-org"),
                "X-GitHub-Delivery": "deliv-2",
            },
        )
        assert resp_ok.status_code == 200
        assert mock_service.call_args.kwargs["app_config"].key == "org"

    def test_secret_manager_hot_reload_upsert_remove_and_public_metadata(self, monkeypatch):
        invalidate_apps_cache()
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        monkeypatch.setenv("GITHUB_APPS_SECRET", "github-apps-json")
        monkeypatch.delenv("GITHUB_APPS_JSON", raising=False)
        assert can_manage_github_apps() is True

        initial_apps = [
            {
                "key": "personal",
                "app_id": "1001",
                "installation_id": "5001",
                "private_key": "SECRET_PEM_1",
                "webhook_secret": "SECRET_HOOK_1",
                "runner_group": "",
            }
        ]
        encoded_initial = base64.b64encode(json.dumps(initial_apps).encode("utf-8")).decode("ascii")
        session = MagicMock()

        def _resp(code, data):
            r = MagicMock()
            r.status_code = code
            r.json.return_value = data
            r.text = str(data)
            return r

        session.request.return_value = _resp(200, {"payload": {"data": encoded_initial}})

        with patch.object(GCloudClient, "_get_session", return_value=session):
            apps1 = load_github_apps()
            apps2 = load_github_apps()  # served from 60s cache
            assert len(apps1) == 1 and apps1[0].key == "personal"
            assert len(apps2) == 1
            assert session.request.call_count == 1

            meta = list_public_apps_metadata("https://runner.example.com")
            assert len(meta) == 1
            assert meta[0]["webhook_url"] == "https://runner.example.com/webhook/personal"
            assert meta[0]["manage_url"] == "https://github.com/settings/installations/5001"
            assert "private_key" not in meta[0] and "webhook_secret" not in meta[0]

            # Upsert second app -> writes new Secret Manager version & updates cache.
            session.request.side_effect = [
                _resp(200, {"payload": {"data": encoded_initial}}),
                _resp(200, {"name": "projects/example-ctrl/secrets/github-apps-json/versions/2"}),
            ]
            updated = upsert_github_app_in_secret(
                {
                    "key": "org2",
                    "app_id": "2002",
                    "installation_id": "6002",
                    "private_key": "PEM_2",
                    "webhook_secret": "HOOK_2",
                }
            )
            assert [a.key for a in updated] == ["personal", "org2"]
            add_call = session.request.call_args_list[-1]
            assert add_call.args[0] == "POST"
            assert add_call.args[1].endswith("/secrets/github-apps-json:addVersion")

            # Remove org2 succeeds; removing last remaining app is refused.
            encoded_two = base64.b64encode(
                json.dumps([a.to_secret_dict() for a in updated]).encode("utf-8")
            ).decode("ascii")
            session.request.side_effect = [
                _resp(200, {"payload": {"data": encoded_two}}),
                _resp(200, {"name": "projects/example-ctrl/secrets/github-apps-json/versions/3"}),
            ]
            after_remove = remove_github_app_from_secret("org2")
            assert [a.key for a in after_remove] == ["personal"]

            session.request.side_effect = [_resp(200, {"payload": {"data": encoded_initial}})]
            with pytest.raises(ValueError, match="last remaining"):
                remove_github_app_from_secret("personal")

        invalidate_apps_cache()
