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

    def test_secret_manager_write_aborts_on_transient_error_and_preserves_private_key_path(
        self, monkeypatch, tmp_path
    ):
        from app.services.app_registry import SecretManagerAccessError

        invalidate_apps_cache()
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        monkeypatch.setenv("GITHUB_APPS_SECRET", "github-apps-json")
        monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))
        monkeypatch.setenv(
            "GITHUB_APPS_JSON",
            json.dumps([{"key": "stale-env", "app_id": "1", "installation_id": "2", "private_key": "P"}]),
        )

        def _resp(code, data):
            r = MagicMock()
            r.status_code = code
            r.json.return_value = data
            r.text = str(data)
            return r

        session = MagicMock()
        # Transient 500 on Secret Manager read must abort, never fall back to stale GITHUB_APPS_JSON.
        session.request.return_value = _resp(500, {"error": "backend"})
        with patch.object(GCloudClient, "_get_session", return_value=session):
            with pytest.raises(SecretManagerAccessError):
                upsert_github_app_in_secret(
                    {"key": "newapp", "app_id": "9", "installation_id": "", "private_key": "K", "webhook_secret": "W"}
                )
        assert session.request.call_count == 1  # Never called addVersion!

        # Preserves private_key_path across updates, tracks exact numeric version in apps_meta.json,
        # and refuses duplicate key when create_only=True.
        existing = [
            {
                "key": "fileapp",
                "app_id": "1001",
                "installation_id": "5001",
                "private_key": "",
                "private_key_path": "/secrets/fileapp.pem",
                "webhook_secret": "W1",
                "runner_group": "",
            }
        ]
        encoded = base64.b64encode(json.dumps(existing).encode("utf-8")).decode("ascii")
        session.request.reset_mock()
        session.request.side_effect = [
            _resp(200, {"payload": {"data": encoded}}),
            _resp(200, {"name": "projects/example-ctrl/secrets/github-apps-json/versions/7"}),
        ]
        with patch.object(GCloudClient, "_get_session", return_value=session):
            updated = upsert_github_app_in_secret(
                {"key": "org2", "app_id": "2002", "installation_id": "", "private_key": "P2", "webhook_secret": "W2"},
                create_only=True,
            )
        assert updated[0].private_key_path == "/secrets/fileapp.pem"
        meta_path = tmp_path / "apps_meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["secret_version"] == "7"
        assert meta["lock_until"] == 0

        # Duplicate create_only=True is rejected cleanly before writing.
        encoded_two = base64.b64encode(
            json.dumps([a.to_secret_dict() for a in updated]).encode("utf-8")
        ).decode("ascii")
        session.request.reset_mock()
        session.request.side_effect = [_resp(200, {"payload": {"data": encoded_two}})]
        with patch.object(GCloudClient, "_get_session", return_value=session):
            with pytest.raises(ValueError, match="already exists"):
                upsert_github_app_in_secret(
                    {"key": "org2", "app_id": "9999", "installation_id": "", "private_key": "PX"},
                    create_only=True,
                )
        # Verify the read used pinned version 7 from apps_meta.json!
        assert "/versions/7:access" in session.request.call_args_list[0].args[1]
        invalidate_apps_cache()

    def test_unfinished_app_excluded_from_webhook_dispatch(self, monkeypatch):
        apps_cfg = [
            {
                "key": "unfinished",
                "app_id": "3003",
                "installation_id": "",
                "private_key": "PEM3",
                "webhook_secret": "secret-unfinished",
            }
        ]
        monkeypatch.setenv("GITHUB_APPS_JSON", json.dumps(apps_cfg))
        body = b'{"action":"queued"}'
        sig = _sign(body, "secret-unfinished")
        assert resolve_app_for_webhook(body, sig, app_key_hint="unfinished") is None
        assert resolve_app_for_webhook(body, sig) is None

    def test_app_is_ready_requires_webhook_secret(self, monkeypatch):
        monkeypatch.setenv(
            "GITHUB_APPS_JSON",
            json.dumps(
                [
                    {
                        "key": "nohook",
                        "app_id": "1001",
                        "installation_id": "5001",
                        "private_key": "PEM",
                        "webhook_secret": "",
                    }
                ]
            ),
        )
        apps = load_github_apps()
        assert apps[0].is_ready is False

    def test_apps_meta_local_path_file_does_not_create_json_directory(self, monkeypatch, tmp_path):
        from app.services.app_registry import _read_apps_meta, _write_apps_meta
        from app.services.pool_service import PoolStore

        pools_file = tmp_path / "pools.json"
        monkeypatch.setenv("POOL_CONFIG_PATH", str(pools_file))
        monkeypatch.delenv("POOL_CONFIG_BUCKET", raising=False)
        store = PoolStore(bucket="", local_path=str(pools_file))

        doc, gen = _read_apps_meta(store)
        assert doc is None
        assert gen == "0"
        assert not pools_file.is_dir()

        new_gen = _write_apps_meta(store, {"secret_version": "4", "lock_until": 0}, expected_generation="0")
        assert new_gen != "0"
        assert not pools_file.is_dir()
        assert (tmp_path / "apps_meta.json").is_file()

        cfg, _ = store.load_config(bypass_cache=True)
        assert isinstance(cfg, dict)

    def test_apps_meta_publish_failure_raises_invalidates_cache_and_releases_prev_version(
        self, monkeypatch, tmp_path
    ):
        from app.services import app_registry

        invalidate_apps_cache()
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        monkeypatch.setenv("GITHUB_APPS_SECRET", "github-apps-json")
        monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))
        monkeypatch.delenv("POOL_CONFIG_BUCKET", raising=False)

        initial = [
            {
                "key": "personal",
                "app_id": "1001",
                "installation_id": "5001",
                "private_key": "PEM_1",
                "webhook_secret": "HOOK_1",
                "runner_group": "",
            }
        ]
        encoded_initial = base64.b64encode(json.dumps(initial).encode("utf-8")).decode("ascii")
        (tmp_path / "apps_meta.json").write_text(
            json.dumps({"secret_version": "4", "lock_until": 0}),
            encoding="utf-8",
        )

        def _resp(code, data):
            r = MagicMock()
            r.status_code = code
            r.json.return_value = data
            r.text = str(data)
            return r

        session = MagicMock()
        session.request.side_effect = [
            _resp(200, {"payload": {"data": encoded_initial}}),
            _resp(200, {"name": "projects/example-ctrl/secrets/github-apps-json/versions/5"}),
        ]

        real_write = app_registry._write_apps_meta
        write_calls = []

        def _flaky_write(store, payload, expected_generation=None):
            write_calls.append(dict(payload))
            # Call 1 acquires lock; call 2 tries to publish version 5 -> fail; call 3 releases lock with prev_version.
            if len(write_calls) == 2:
                raise RuntimeError("GCS metadata unavailable")
            return real_write(store, payload, expected_generation=expected_generation)

        with patch.object(GCloudClient, "_get_session", return_value=session), patch.object(
            app_registry, "_write_apps_meta", side_effect=_flaky_write
        ):
            with pytest.raises(RuntimeError, match="apps_meta.json"):
                upsert_github_app_in_secret(
                    {
                        "key": "org2",
                        "app_id": "2002",
                        "installation_id": "6002",
                        "private_key": "PEM_2",
                        "webhook_secret": "HOOK_2",
                    }
                )

        assert len(write_calls) == 3
        assert write_calls[1]["secret_version"] == "5"
        assert write_calls[2]["secret_version"] == "4"
        assert write_calls[2]["lock_until"] == 0
        assert app_registry._apps_cache["apps"] is None
        meta = json.loads((tmp_path / "apps_meta.json").read_text(encoding="utf-8"))
        assert meta["secret_version"] == "4"
        assert meta["lock_until"] == 0
        invalidate_apps_cache()
