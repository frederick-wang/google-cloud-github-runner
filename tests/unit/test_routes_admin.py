from datetime import datetime, timedelta, timezone
import re
import time
from unittest.mock import Mock, patch

import flask.sessions

from app.routes.admin import clear_admin_caches
from app.services.pool_service import PoolStore


def _extract_csrf(html_bytes):
    match = re.search(rb'name="csrf_token"\s+value="([0-9a-f]+)"', html_bytes)
    assert match, "csrf_token hidden input not found"
    return match.group(1).decode("ascii")


def _login(client, password="strong-admin-password-123"):
    resp = client.post("/admin/login", data={"password": password}, follow_redirects=False)
    assert resp.status_code == 302
    dash = client.get("/admin/")
    assert dash.status_code == 200
    return _extract_csrf(dash.data), dash


def _freeze_clock(monkeypatch, clock):
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(clock["now"], tz=tz)

    monkeypatch.setattr(flask.sessions, "datetime", FrozenDateTime)
    monkeypatch.setattr(time, "time", lambda: clock["now"])


def _configure_admin_session_test(client, monkeypatch, tmp_path, clock, lifetime=timedelta(hours=24)):
    monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
    monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))
    client.application.config["PERMANENT_SESSION_LIFETIME"] = lifetime
    _freeze_clock(monkeypatch, clock)


class TestAdminAuthAndSecurity:
    def setup_method(self):
        clear_admin_caches()

    def test_refuses_empty_or_project_id_password(self, client, monkeypatch):
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-proj-a")
        monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
        monkeypatch.delenv("SETUP_PASSWORD", raising=False)

        resp = client.get("/admin/login")
        assert resp.status_code == 200
        assert b"ADMIN_PASSWORD" in resp.data

        # Setting password equal to GOOGLE_CLOUD_PROJECT must still be rejected.
        monkeypatch.setenv("ADMIN_PASSWORD", "example-proj-a")
        post = client.post("/admin/login", data={"password": "example-proj-a"})
        assert post.status_code == 403

    def test_login_rate_limit_blocks_after_ten_failures(self, client, monkeypatch):
        monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
        for _ in range(10):
            r = client.post("/admin/login", data={"password": "wrong"})
            assert r.status_code == 401
        blocked = client.post("/admin/login", data={"password": "strong-admin-password-123"})
        assert blocked.status_code == 429

    @patch("app.routes.admin.GCloudClient")
    def test_csrf_required_on_admin_posts(self, mock_gc_cls, client, monkeypatch, tmp_path):
        monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
        monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))
        mock_gc = mock_gc_cls.return_value
        mock_gc.get_project_quotas.return_value = {}
        mock_gc.list_runner_instances.return_value = []

        _login(client)
        bad = client.post("/admin/pools/save", data={"new_key": "p1"})
        assert bad.status_code == 403


class TestAdminSessionLifecycle:
    def setup_method(self):
        clear_admin_caches()

    @patch("app.routes.admin.list_public_apps_metadata", return_value=[])
    @patch("app.routes.admin.GCloudClient")
    def test_admin_session_slides_across_original_lifetime(
        self, mock_gc_cls, mock_meta, client, monkeypatch, tmp_path
    ):
        mock_gc_cls.return_value.get_project_quotas.return_value = {}
        mock_gc_cls.return_value.list_runner_instances.return_value = []
        clock = {"now": 1_700_000_000.0}
        _configure_admin_session_test(client, monkeypatch, tmp_path, clock)

        login = client.post("/admin/login", data={"password": "strong-admin-password-123"})
        assert login.status_code == 302
        assert client.get_cookie("session").expires == datetime.fromtimestamp(clock["now"] + 86400, tz=timezone.utc)

        immediate = client.get("/admin/api/state")
        assert immediate.status_code == 200
        assert "Set-Cookie" not in immediate.headers

        clock["now"] += 899
        before_interval = client.get("/admin/api/state")
        assert before_interval.status_code == 200
        assert "Set-Cookie" not in before_interval.headers

        clock["now"] += 1
        refreshed = client.get("/admin/api/state")
        assert refreshed.status_code == 200
        assert "Set-Cookie" in refreshed.headers
        assert client.get_cookie("session").expires == datetime.fromtimestamp(clock["now"] + 86400, tz=timezone.utc)

        clock["now"] += 10
        steady_poll = client.get("/admin/api/state")
        assert steady_poll.status_code == 200
        assert "Set-Cookie" not in steady_poll.headers

        clock["now"] += 85491
        after_original_lifetime = client.get("/admin/api/state")
        assert after_original_lifetime.status_code == 200

    @patch("app.routes.admin.list_public_apps_metadata", return_value=[])
    @patch("app.routes.admin.GCloudClient")
    def test_admin_session_expires_after_idle_lifetime(
        self, mock_gc_cls, mock_meta, client, monkeypatch, tmp_path
    ):
        mock_gc_cls.return_value.get_project_quotas.return_value = {}
        mock_gc_cls.return_value.list_runner_instances.return_value = []
        clock = {"now": 1_700_000_000.0}
        _configure_admin_session_test(client, monkeypatch, tmp_path, clock)

        login = client.post("/admin/login", data={"password": "strong-admin-password-123"})
        assert login.status_code == 302

        clock["now"] += 3601
        hidden_gap = client.get("/admin/api/state")
        assert hidden_gap.status_code == 200
        assert "Set-Cookie" in hidden_gap.headers

        clock["now"] += 86401
        expired = client.get("/admin/api/state")
        assert expired.status_code == 401
        assert "Set-Cookie" not in expired.headers

    @patch("app.routes.admin.list_public_apps_metadata", return_value=[])
    @patch("app.routes.admin.GCloudClient")
    def test_admin_session_refresh_interval_caps_at_half_short_lifetime(
        self, mock_gc_cls, mock_meta, client, monkeypatch, tmp_path
    ):
        mock_gc_cls.return_value.get_project_quotas.return_value = {}
        mock_gc_cls.return_value.list_runner_instances.return_value = []
        clock = {"now": 1_700_000_000.0}
        _configure_admin_session_test(client, monkeypatch, tmp_path, clock, lifetime=timedelta(seconds=60))

        login = client.post("/admin/login", data={"password": "strong-admin-password-123"})
        assert login.status_code == 302

        clock["now"] += 30
        refreshed = client.get("/admin/api/state")
        assert refreshed.status_code == 200
        assert "Set-Cookie" in refreshed.headers
        assert client.get_cookie("session").expires == datetime.fromtimestamp(clock["now"] + 60, tz=timezone.utc)

        clock["now"] += 31
        after_original_lifetime = client.get("/admin/api/state")
        assert after_original_lifetime.status_code == 200

    @patch("app.routes.admin.list_public_apps_metadata", return_value=[])
    @patch("app.routes.admin.GCloudClient")
    def test_rejected_admin_requests_do_not_renew_session(
        self, mock_gc_cls, mock_meta, client, monkeypatch, tmp_path
    ):
        mock_gc_cls.return_value.get_project_quotas.return_value = {}
        mock_gc_cls.return_value.list_runner_instances.return_value = []
        clock = {"now": 1_700_000_000.0}
        _configure_admin_session_test(client, monkeypatch, tmp_path, clock)

        login = client.post("/admin/login", data={"password": "strong-admin-password-123"})
        assert login.status_code == 302

        clock["now"] += 1000
        csrf_rejected = client.post("/admin/pools/save", data={})
        assert csrf_rejected.status_code == 403
        assert "Set-Cookie" not in csrf_rejected.headers

        monkeypatch.setenv("ADMIN_PASSWORD", "")
        locked = client.get("/admin/api/state")
        assert locked.status_code == 403
        assert "Set-Cookie" not in locked.headers

    @patch("app.routes.admin.list_public_apps_metadata", return_value=[])
    @patch("app.routes.admin.GCloudClient")
    def test_logout_and_unauthenticated_requests_do_not_renew_session(
        self, mock_gc_cls, mock_meta, client, monkeypatch, tmp_path
    ):
        mock_gc_cls.return_value.get_project_quotas.return_value = {}
        mock_gc_cls.return_value.list_runner_instances.return_value = []
        clock = {"now": 1_700_000_000.0}
        _configure_admin_session_test(client, monkeypatch, tmp_path, clock)

        unauthenticated = client.get("/admin/api/state")
        assert unauthenticated.status_code == 401
        assert "Set-Cookie" not in unauthenticated.headers

        csrf, _ = _login(client)
        clock["now"] += 1000
        logout = client.post("/admin/logout", data={"csrf_token": csrf})
        assert logout.status_code == 302
        assert client.get_cookie("session") is None

        after_logout = client.get("/admin/api/state")
        assert after_logout.status_code == 401
        assert "Set-Cookie" not in after_logout.headers


class TestAdminPoolAndInstanceOperations:
    def setup_method(self):
        clear_admin_caches()

    @patch("app.routes.admin.GCloudClient")
    def test_save_check_archive_and_server_validated_delete(self, mock_gc_cls, client, monkeypatch, tmp_path):
        monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
        monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "analytics_firestore_enabled": False,
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-proj-a",
                        "zones": ["asia-east2-a", "asia-east2-b"],
                        "weight": 50,
                        "enabled": True,
                    }
                ],
            }
        )

        mock_gc = mock_gc_cls.return_value
        mock_gc.get_project_quotas.return_value = {
            "cpus_all_regions": (8.0, 64.0),
            "ssd_total_gb": (100.0, 2000.0),
        }
        mock_gc.list_templates.return_value = [
            {"name": "gcp-mid-20260101000001"},
            {"name": "gcp-slim-20260101000001"},
        ]
        mock_gc.list_runner_instances.side_effect = lambda project_id=None, zone=None: (
            [
                {
                    "name": "gcp-runner-p1-0123456789abcdef",
                    "status": "RUNNING",
                    "creation_timestamp": "2026-12-18T10:00:00Z",
                    "zone": "asia-east2-a",
                    "project_id": "example-proj-a",
                    "labels": {"gha-runner": "gcp-mid", "gha-owner": "org", "gha-repo": "repo"},
                }
            ]
            if zone == "asia-east2-a"
            else []
        )

        csrf, dash = _login(client)
        assert b"8 / 64" in dash.data
        assert b"100 / 2000" in dash.data
        assert b"gcp-runner-p1-0123456789abcdef" in dash.data

        # Add pool p2 and adjust p1 weight to 70.
        resp = client.post(
            "/admin/pools/save",
            data={
                "csrf_token": csrf,
                "weight_p1": "70",
                "zones_p1": "asia-east2-a, asia-east2-b",
                "templates_p1": "*",
                "new_key": "p2",
                "new_project_id": "example-proj-b",
                "new_zones": "asia-east2-a",
                "new_templates": "*",
                "new_weight": "30",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert store.get_pool("p1", bypass_cache=True).weight == 70
        assert store.get_pool("p1", bypass_cache=True).allowed_templates == []
        assert store.get_pool("p2", bypass_cache=True).project_id == "example-proj-b"
        assert store.get_pool("p2", bypass_cache=True).allowed_templates == []

        # Check diagnostics on p1.
        chk = client.post("/admin/pools/p1/check", data={"csrf_token": csrf}, follow_redirects=True)
        assert b"p1 OK" in chk.data
        assert b"gcp-mid" in chk.data

        # Removing p1 while VM is active archives instead of deleting.
        rem = client.post("/admin/pools/p1/remove", data={"csrf_token": csrf}, follow_redirects=True)
        assert b"p1: archived" in rem.data
        assert store.get_pool("p1", bypass_cache=True).archived is True

        # Reject invalid instance name or unknown pool on delete; allow valid server-resolved delete.
        bad_del = client.post(
            "/admin/instances/delete",
            data={"csrf_token": csrf, "pool_key": "p1", "zone": "asia-east2-a", "instance_name": "not-a-runner"},
            follow_redirects=True,
        )
        assert b"Invalid instance name" in bad_del.data
        mock_gc.delete_runner_instance.assert_not_called()

        ok_del = client.post(
            "/admin/instances/delete",
            data={
                "csrf_token": csrf,
                "pool_key": "p1",
                "zone": "asia-east2-a",
                "instance_name": "gcp-runner-p1-0123456789abcdef",
            },
            follow_redirects=True,
        )
        assert ok_del.status_code == 200
        mock_gc.delete_runner_instance.assert_called_once_with(
            "gcp-runner-p1-0123456789abcdef",
            delivery_id="admin-delete",
            project_id="example-proj-a",
            zone="asia-east2-a",
            ignore_not_found=True,
        )

    @patch("app.routes.admin.AnalyticsService")
    @patch("app.routes.admin.GCloudClient")
    def test_toggle_analytics_probes_firestore_before_enabling(
        self, mock_gc_cls, mock_analytics_cls, client, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
        monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))
        store = PoolStore(local_path=str(tmp_path))
        store.save_config({"analytics_firestore_enabled": False, "pools": []})

        mock_gc_cls.return_value.get_project_quotas.return_value = {}
        mock_gc_cls.return_value.list_runner_instances.return_value = []

        # Probe fails -> stays disabled and displays setup command.
        mock_analytics = Mock()
        mock_analytics.probe_database.return_value = (
            False,
            "gcloud firestore databases create --project=test-project --location=us-central1 --type=firestore-native",
        )
        mock_analytics_cls.return_value = mock_analytics

        csrf, _ = _login(client)
        r1 = client.post("/admin/analytics/toggle", data={"csrf_token": csrf}, follow_redirects=True)
        assert b"gcloud firestore databases create" in r1.data
        assert store.is_analytics_enabled() is False

        # Probe succeeds -> toggles ON.
        mock_analytics.probe_database.return_value = (True, "")
        mock_analytics.get_summary.return_value = {"by_pool": [], "recent": []}
        r2 = client.post("/admin/analytics/toggle", data={"csrf_token": csrf}, follow_redirects=True)
        assert b"Analytics:" in r2.data
        assert b"btn-active" in r2.data
        assert store.is_analytics_enabled() is True

    @patch("app.routes.admin.GCloudClient")
    def test_bilingual_zero_native_title_and_api_state(self, mock_gc_cls, client, monkeypatch, tmp_path):
        monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
        monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))
        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "analytics_firestore_enabled": False,
                "pools": [
                    {"key": "p1", "project_id": "example-proj-a", "zones": ["asia-east2-a"], "weight": 25},
                ],
            }
        )
        mock_gc = mock_gc_cls.return_value
        mock_gc.get_project_quotas.return_value = {"cpus_all_regions": (4.0, 64.0), "ssd_total_gb": (50.0, 2000.0)}
        mock_gc.list_runner_instances.return_value = []

        # Login page has zero native title= attributes and renders Chinese on ?lang=zh.
        login_zh = client.get("/admin/login?lang=zh")
        assert login_zh.status_code == 200
        assert b'title="' not in login_zh.data
        assert "Runner 资源池".encode("utf-8") in login_zh.data

        csrf, _ = _login(client)
        dash_zh = client.get("/admin/?lang=zh")
        assert dash_zh.status_code == 200
        assert b'title="' not in dash_zh.data
        assert "Worker 算力池".encode("utf-8") in dash_zh.data
        assert b'id="ui-tooltip"' in dash_zh.data

        dash_en = client.get("/admin/?lang=en")
        assert dash_en.status_code == 200
        assert b'title="' not in dash_en.data
        assert b"Worker Pools" in dash_en.data
        assert b'data-login-url="/admin/login"' in dash_en.data

        api = client.get("/admin/api/state")
        assert api.status_code == 200
        data = api.get_json()
        assert data["active_count"] == 0
        assert data["pools"][0]["cpu_text"] == "4 / 64"
        assert data["pools"][0]["state_label_zh"] == "运行中"

    @patch("app.routes.admin.GCloudClient")
    def test_pool_preflight_and_safe_add(self, mock_gc_cls, client, monkeypatch, tmp_path):
        monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
        monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))
        store = PoolStore(local_path=str(tmp_path))
        store.save_config({"analytics_firestore_enabled": False, "pools": []})

        mock_gc = mock_gc_cls.return_value
        mock_gc.get_project_quotas.return_value = {"cpus_all_regions": (0.0, 64.0), "ssd_total_gb": (0.0, 2000.0)}
        mock_gc.list_templates.return_value = [{"name": "gcp-slim-202612190000000001"}]
        mock_gc.list_runner_instances.return_value = []

        csrf, _ = _login(client)

        # Preflight passes -> JSON ok=True with all 3 checks green.
        pf_ok = client.post(
            "/admin/pools/preflight",
            json={"project_id": "example-proj-ready", "zones": "asia-east2-a, asia-east2-b"},
            headers={"X-CSRF-Token": csrf},
        )
        assert pf_ok.status_code == 200
        body = pf_ok.get_json()
        assert body["ok"] is True
        assert body["checks"]["templates"]["templates"] == ["gcp-slim"]

        # Adding ready pool activates immediately.
        r_ok = client.post(
            "/admin/pools/add",
            data={
                "csrf_token": csrf,
                "new_key": "p2",
                "new_project_id": "example-proj-ready",
                "new_zones": "asia-east2-a",
                "new_templates": "*",
                "new_weight": "50",
            },
            follow_redirects=True,
        )
        assert r_ok.status_code == 200
        p2 = store.get_pool("p2", bypass_cache=True)
        assert p2 is not None and p2.enabled is True and p2.allowed_templates == []

        # Adding unprepared pool (no templates yet) safely saves it as Paused (enabled=False).
        mock_gc.list_templates.return_value = []
        r_paused = client.post(
            "/admin/pools/add",
            data={
                "csrf_token": csrf,
                "new_key": "p3",
                "new_project_id": "example-proj-unready",
                "new_zones": "asia-east2-a",
                "new_weight": "50",
            },
            follow_redirects=True,
        )
        assert r_paused.status_code == 200
        assert b"Paused" in r_paused.data
        p3 = store.get_pool("p3", bypass_cache=True)
        assert p3 is not None and p3.enabled is False

    @patch("app.routes.admin.requests.get")
    @patch("app.routes.admin.build_github_client")
    @patch("app.routes.admin.upsert_github_app_in_secret")
    @patch("app.routes.admin.remove_github_app_from_secret")
    @patch("app.routes.admin.GitHubService.exchange_code")
    @patch("app.routes.admin.GCloudClient")
    def test_github_app_manifest_onboarding_lifecycle(
        self,
        mock_gc_cls,
        mock_exchange,
        mock_remove_app,
        mock_upsert_app,
        mock_build_gh,
        mock_req_get,
        client,
        monkeypatch,
        tmp_path,
    ):
        monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
        monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        monkeypatch.setenv("PUBLIC_BASE_URL", "https://runners.example.com")
        monkeypatch.setenv("GITHUB_APPS_SECRET", "github-apps-json")
        monkeypatch.setenv(
            "GITHUB_APPS_JSON",
            '[{"key":"personal","app_id":"1001","installation_id":"5001","private_key":"P1","webhook_secret":"W1"}]',
        )
        store = PoolStore(local_path=str(tmp_path))
        store.save_config({"analytics_firestore_enabled": False, "pools": []})
        mock_gc_cls.return_value.get_project_quotas.return_value = {}
        mock_gc_cls.return_value.list_runner_instances.return_value = []

        csrf, _ = _login(client)

        # 1. Generate manifest for new org (state passed via GitHub action URL query string, clean redirect_url).
        with patch("app.routes.admin.load_github_apps", return_value=[]):
            m_resp = client.post(
                "/admin/apps/manifest",
                json={"app_key": "org2", "target_type": "org", "org_name": "example-org"},
                headers={"X-CSRF-Token": csrf},
            )
        assert m_resp.status_code == 200
        m_data = m_resp.get_json()
        with client.session_transaction() as sess:
            state_nonce = sess["pending_gh_app"]["state"]
        assert m_data["github_action_url"] == (
            f"https://github.com/organizations/example-org/settings/apps/new?state={state_nonce}"
        )
        assert "https://runners.example.com/webhook/org2" in m_data["manifest"]
        assert '"redirect_url": "https://runners.example.com/admin/apps/callback"' in m_data["manifest"]

        # 2. Callback exchanges code, writes credentials directly to Secret Manager, redirects to install URL.
        mock_exchange.return_value = {
            "id": 2002,
            "pem": "-----BEGIN RSA PRIVATE KEY-----\nTEST\n-----END RSA PRIVATE KEY-----",
            "webhook_secret": "whsec-new",
            "slug": "gcp-runner-example-org",
        }
        cb = client.get(f"/admin/apps/callback?code=temp-code&state={state_nonce}")
        assert cb.status_code == 302
        assert cb.headers["Location"] == "https://github.com/apps/gcp-runner-example-org/installations/new"
        mock_upsert_app.assert_called_once()
        assert mock_upsert_app.call_args.args[0]["key"] == "org2"
        assert mock_upsert_app.call_args.args[0]["installation_id"] == ""
        assert mock_upsert_app.call_args.kwargs.get("create_only") is True

        # 3. Complete verifies installation_id belongs to app_id 2002 and intended org before binding.
        mock_app_cfg = Mock(key="org2", app_id="2002", installation_id="")
        mock_build_gh.return_value._app_jwt_headers.return_value = {"Authorization": "Bearer jwt"}
        mock_inst_resp = Mock(status_code=200)
        mock_inst_resp.json.return_value = {"id": 9009, "app_id": 2002, "account": {"login": "example-org"}}
        mock_req_get.return_value = mock_inst_resp

        with patch("app.routes.admin.get_app_by_key", return_value=mock_app_cfg):
            comp = client.get("/admin/apps/complete?installation_id=9009", follow_redirects=True)
        assert comp.status_code == 200
        assert b"Connected GitHub App org2" in comp.data
        assert mock_upsert_app.call_args.args[0] == {"key": "org2", "installation_id": "9009"}

        # 4. Remove app endpoint invokes Secret Manager removal helper.
        rem = client.post("/admin/apps/org2/remove", data={"csrf_token": csrf}, follow_redirects=True)
        assert rem.status_code == 200
        mock_remove_app.assert_called_once_with("org2")

    @patch("app.routes.admin.AnalyticsService")
    @patch("app.routes.admin.GCloudClient")
    def test_api_state_no_set_cookie_analytics_cache_and_stale_generation_guard(
        self, mock_gc_cls, mock_analytics_cls, client, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
        monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))
        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "analytics_firestore_enabled": True,
                "pools": [
                    {"key": "p1", "project_id": "example-p1", "zones": ["asia-east2-a"], "weight": 50, "enabled": True}
                ],
            }
        )
        mock_gc_cls.return_value.get_project_quotas.return_value = {}
        mock_gc_cls.return_value.list_runner_instances.return_value = []
        mock_analytics_cls.return_value.get_summary.return_value = {"by_pool": [], "recent": []}

        csrf, _ = _login(client)

        # Polling /admin/api/state must not emit Set-Cookie and must cache Firestore summary.
        r1 = client.get("/admin/api/state")
        assert r1.status_code == 200
        assert "Set-Cookie" not in r1.headers
        gen1 = r1.get_json()["generation"]
        assert gen1

        r2 = client.get("/admin/api/state")
        assert r2.status_code == 200
        assert mock_analytics_cls.return_value.get_summary.call_count == 1

        # Manual refresh (?force=1) bypasses analytics cache.
        r3 = client.get("/admin/api/state?force=1")
        assert r3.status_code == 200
        assert mock_analytics_cls.return_value.get_summary.call_count == 2

        # Saving with stale expected_generation is rejected without clobbering concurrent changes.
        r_stale = client.post(
            "/admin/pools/save",
            data={
                "csrf_token": csrf,
                "expected_generation": "stale-gen-999",
                "pool_key": ["p1"],
                "project_id_p1": "example-p1",
                "zones_p1": "asia-east2-a",
                "weight_p1": "99",
            },
            follow_redirects=True,
        )
        assert r_stale.status_code == 200
        assert b"Configuration changed in another session" in r_stale.data
        assert store.get_pool("p1", bypass_cache=True).weight == 50

    @patch("app.routes.admin.GCloudClient")
    def test_preflight_filters_routable_templates_and_checks_whitelist(
        self, mock_gc_cls, client, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
        monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))
        store = PoolStore(local_path=str(tmp_path))
        store.save_config({"analytics_firestore_enabled": False, "pools": []})

        mock_gc = mock_gc_cls.return_value
        mock_gc.get_project_quotas.return_value = {"cpus_all_regions": (0.0, 64.0), "ssd_total_gb": (0.0, 2000.0)}
        mock_gc.list_templates.return_value = [
            {"name": "web-server-template-20260101"},
            {"name": "gcp-slim-202612190000000001"},
        ]

        csrf, _ = _login(client)

        # Non-runner template is ignored; only gcp-slim counts, and whitelist mismatch fails preflight.
        pf_mismatch = client.post(
            "/admin/pools/preflight",
            json={
                "project_id": "example-proj-ready",
                "zones": "asia-east2-a",
                "allowed_templates": "gcp-std",
            },
            headers={"X-CSRF-Token": csrf},
        )
        assert pf_mismatch.status_code == 200
        body = pf_mismatch.get_json()
        assert body["ok"] is False
        assert body["checks"]["templates"]["ok"] is False
        assert body["checks"]["templates"]["templates"] == ["gcp-slim"]

    @patch("app.routes.admin.requests.get")
    @patch("app.routes.admin.build_github_client")
    @patch("app.routes.admin.remove_github_app_from_secret")
    @patch("app.routes.admin.GCloudClient")
    def test_manifest_loopback_guard_complete_org_check_and_remove_blocked_by_pending(
        self, mock_gc_cls, mock_remove_app, mock_build_gh, mock_req_get, client, monkeypatch, tmp_path
    ):
        import time

        monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
        monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        monkeypatch.setenv("GITHUB_APPS_SECRET", "github-apps-json")
        monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)

        store = PoolStore(local_path=str(tmp_path))
        store.save_config({"analytics_firestore_enabled": False, "pools": []})
        store.save_pending(
            {
                "inflight_ops": [{"op_name": "op-1", "app_key": "org2", "created_at": time.time()}],
                "queued_retries": [],
                "last_delivery_check_ts": 0,
                "last_full_sweep_ts": 0,
            }
        )
        mock_gc_cls.return_value.get_project_quotas.return_value = {}
        mock_gc_cls.return_value.list_runner_instances.return_value = []

        csrf, _ = _login(client)

        # Loopback host without PUBLIC_BASE_URL is refused with 400.
        with patch("app.routes.admin.load_github_apps", return_value=[]):
            r_loop = client.post(
                "/admin/apps/manifest",
                json={"app_key": "org2", "target_type": "org", "org_name": "expected-org"},
                headers={"X-CSRF-Token": csrf},
            )
        assert r_loop.status_code == 400
        assert "PUBLIC_BASE_URL" in r_loop.get_json()["error"]

        # /admin/apps/complete rejects wrong org account login.
        with client.session_transaction() as sess:
            sess["pending_gh_install"] = {
                "key": "org2",
                "app_id": "2002",
                "intended_org": "expected-org",
                "ts": time.time(),
            }
        mock_app_cfg = Mock(key="org2", app_id="2002", installation_id="")
        mock_build_gh.return_value._app_jwt_headers.return_value = {"Authorization": "Bearer jwt"}
        mock_inst_resp = Mock(status_code=200)
        mock_inst_resp.json.return_value = {"id": 9009, "app_id": 2002, "account": {"login": "other-org"}}
        mock_req_get.return_value = mock_inst_resp

        with patch("app.routes.admin.get_app_by_key", return_value=mock_app_cfg):
            r_wrong_org = client.get("/admin/apps/complete?installation_id=9009", follow_redirects=True)
        assert r_wrong_org.status_code == 200
        assert b"does not match expected organization" in r_wrong_org.data

        # Removing an App with inflight ops in pending.json is blocked.
        r_rem = client.post("/admin/apps/org2/remove", data={"csrf_token": csrf}, follow_redirects=True)
        assert r_rem.status_code == 200
        assert b"pending operations" in r_rem.data
        mock_remove_app.assert_not_called()

    @patch("app.routes.admin.GCloudClient")
    def test_non_persistent_pool_view_is_readonly(self, mock_gc_cls, client, monkeypatch):
        monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
        monkeypatch.delenv("POOL_CONFIG_BUCKET", raising=False)
        monkeypatch.delenv("POOL_CONFIG_PATH", raising=False)
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-single")
        monkeypatch.setenv("GOOGLE_CLOUD_ZONE", "asia-east2-a")
        mock_gc_cls.return_value.get_project_quotas.return_value = {}
        mock_gc_cls.return_value.list_runner_instances.return_value = []

        _login(client)
        page = client.get("/admin/?lang=en")
        assert page.status_code == 200
        assert b"readonly" in page.data
        assert b"/admin/pools/default/toggle" not in page.data

    @patch("app.routes.admin.AnalyticsService")
    @patch("app.routes.admin.GCloudClient")
    def test_seven_languages_rtl_custom_select_dialogs_and_localized_outcome_pills(
        self, mock_gc_cls, mock_analytics_cls, client, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
        monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        monkeypatch.setenv("GITHUB_APPS_SECRET", "github-apps-json")
        monkeypatch.setenv(
            "GITHUB_APPS_JSON",
            '[{"key":"personal","app_id":"1001","installation_id":"5001","private_key":"P1","webhook_secret":"W1"}]',
        )
        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "analytics_firestore_enabled": True,
                "pools": [
                    {"key": "p1", "project_id": "example-p1", "zones": ["asia-east2-a"], "weight": 50, "enabled": True}
                ],
            }
        )
        mock_gc = mock_gc_cls.return_value
        mock_gc.get_project_quotas.return_value = {"cpus_all_regions": (4.0, 64.0), "ssd_total_gb": (50.0, 2000.0)}
        mock_gc.list_runner_instances.return_value = [
            {
                "name": "gcp-runner-p1-aaaabbbbccccdddd",
                "status": "RUNNING",
                "creation_timestamp": "2026-12-19T08:00:00Z",
                "zone": "asia-east2-a",
                "project_id": "example-p1",
                "labels": {"gha-runner": "gcp-mid", "gha-owner": "org", "gha-repo": "repo", "gha-app": "personal"},
            }
        ]
        mock_analytics_cls.return_value.get_summary.return_value = {
            "by_pool": [
                {
                    "pool_key": "p1",
                    "created": 7,
                    "completed": 7,
                    "failover": 0,
                    "failed": 0,
                    "last_used_at": "2026-12-19T08:21:53Z",
                }
            ],
            "recent": [
                {
                    "created_at": "2026-12-19T08:21:53Z",
                    "pool_key": "p1",
                    "zone": "asia-east2-a",
                    "template": "gcp-mid",
                    "repo": "org/repo",
                    "duration_text": "04:35",
                    "outcome": "completed",
                    "reason": "",
                    "job_url": "https://github.com/org/repo/actions/runs/201/job/101",
                },
                {
                    "created_at": "2026-12-19T08:20:00Z",
                    "pool_key": "p1",
                    "zone": "asia-east2-a",
                    "template": "gcp-mid",
                    "repo": "org/repo",
                    "outcome": "created",
                    "reason": "",
                },
            ],
        }

        expected_titles = {
            "zh": ("ltr", "Runner 资源池", "已完成", "已建机", "运行中"),
            "en": ("ltr", "Runner Pool", "Completed", "Created", "Running"),
            "fr": ("ltr", "Pool de Runners", "Terminée", "Créée", "En cours"),
            "ru": ("ltr", "Пул раннеров", "Завершена", "Создана", "Работает"),
            "es": ("ltr", "Pool de Runners", "Completada", "Creada", "En ejecución"),
            "ja": ("ltr", "Runner プール", "完了", "作成済", "稼働中"),
            "ar": ("rtl", "مجموعة المشغّلات", "مكتمل", "تم الإنشاء", "يعمل"),
        }
        for code, (direction, title, _, _, _) in expected_titles.items():
            login_resp = client.get(f"/admin/login?lang={code}")
            assert login_resp.status_code == 200
            login_html = login_resp.data.decode("utf-8")
            login_rendered = re.sub(
                r'<script id="i18n-catalog"[^>]*>.*?</script>', "", login_html, flags=re.S
            )
            assert f'lang="{code}" data-lang="{code}" dir="{direction}"' in login_rendered
            assert "<select" not in login_rendered
            assert 'title="' not in login_rendered
            assert "ltr-input" in login_rendered
            assert f">{title}<" in login_rendered
            cat_match = re.search(r'<script id="i18n-catalog"[^>]*>(.*?)</script>', login_html, re.S)
            assert cat_match is not None
            assert '"login.sign_in"' in cat_match.group(1)
            assert '"pool.add_title"' not in cat_match.group(1)

        csrf, _ = _login(client)
        with patch("app.routes.admin.list_public_apps_metadata", return_value=[]):
            for code, (direction, title, done_txt, created_txt, run_txt) in expected_titles.items():
                resp = client.get(f"/admin/?lang={code}")
                assert resp.status_code == 200
                html = resp.data.decode("utf-8")
                rendered = re.sub(
                    r'<script id="i18n-catalog"[^>]*>.*?</script>', "", html, flags=re.S
                )
                assert f'lang="{code}" data-lang="{code}" dir="{direction}"' in rendered
                assert 'title="' not in rendered
                assert "<select" not in rendered
                assert '<dialog id="add-pool-dialog"' in rendered
                assert '<dialog id="add-app-dialog"' in rendered
                assert '<dialog id="confirm-dialog"' in rendered
                assert 'popover="manual"' in rendered
                assert f">{title}<" in rendered
                if code == "zh":
                    assert 'aria-label="帮助说明"' in rendered
                    assert 'aria-label="刷新"' in rendered
                    assert 'aria-label="关闭"' in rendered
                inst_match = re.search(r'id="instances-tbody"[^>]*>(.*?)</tbody>', rendered, re.S)
                assert inst_match and f">{run_txt}<" in inst_match.group(1)
                recent_match = re.search(r'id="analytics-recent-tbody"[^>]*>(.*?)</tbody>', rendered, re.S)
                assert recent_match and f">{done_txt}<" in recent_match.group(1)
                assert f">{created_txt}<" in recent_match.group(1)
                assert 'data-local-ts="2026-12-19T08:21:53Z"' in recent_match.group(1)
                pool_stats_match = re.search(r'id="analytics-pool-tbody"[^>]*>(.*?)</tbody>', rendered, re.S)
                assert pool_stats_match and 'data-local-ts="2026-12-19T08:21:53Z"' in pool_stats_match.group(1)

            # Verify server flash messages localize when admin_lang cookie is set.
            client.set_cookie("admin_lang", "zh")
            flash_resp = client.post(
                "/admin/pools/nonexistent/toggle",
                data={"csrf_token": csrf},
                follow_redirects=True,
            )
            assert flash_resp.status_code == 200
            assert "未找到池 &#39;nonexistent&#39;" in flash_resp.data.decode("utf-8")

    @patch("app.routes.admin.AnalyticsService")
    @patch("app.routes.admin.GCloudClient")
    def test_analytics_recent_renders_duration_and_safe_job_link(
        self, mock_gc_cls, mock_analytics_cls, client, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
        monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "analytics_firestore_enabled": True,
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-p1",
                        "zones": ["asia-east2-a"],
                        "weight": 50,
                        "enabled": True,
                    }
                ],
            }
        )
        mock_gc_cls.return_value.get_project_quotas.return_value = {}
        mock_gc_cls.return_value.list_runner_instances.return_value = []
        mock_analytics_cls.return_value.get_summary.return_value = {
            "by_pool": [],
            "recent": [
                {
                    "created_at": "2026-12-19T11:50:00Z",
                    "pool_key": "p1",
                    "zone": "asia-east2-a",
                    "template": "gcp-std",
                    "repo": "org/repo",
                    "duration_text": "04:35",
                    "outcome": "completed",
                    "reason": "",
                    "job_url": "https://github.com/org/repo/actions/runs/201/job/101",
                },
                {
                    "created_at": "2026-12-19T11:40:00Z",
                    "pool_key": "p1",
                    "zone": "asia-east2-a",
                    "template": "gcp-std",
                    "repo": "org/bad",
                    "duration_text": "",
                    "outcome": "created",
                    "reason": "",
                    "job_url": "javascript:alert(1)",
                },
                {
                    "created_at": "2026-12-19T11:35:00Z",
                    "pool_key": "p1",
                    "zone": "asia-east2-a",
                    "template": "gcp-std",
                    "repo": "",
                    "duration_text": "",
                    "outcome": "created",
                    "reason": "",
                    "job_url": "",
                },
            ],
        }
        _login(client)

        page = client.get("/admin/?lang=en")

        assert page.status_code == 200
        html = page.data.decode("utf-8")
        assert ">DURATION<" in html
        assert ">04:35<" in html
        assert html.index('data-i18n="col.repo"') < html.index('data-i18n="col.duration"')
        assert html.index('data-i18n="col.duration"') < html.index('data-i18n="col.outcome"')
        assert (
            '<td class="num mono" data-label-key="col.duration" data-label="DURATION">'
            '<span class="ltr-token">—</span></td>'
        ) in html
        assert (
            '<a class="ltr-token" href="https://github.com/org/repo/actions/runs/201/job/101" '
            'target="_blank" rel="noopener noreferrer">org/repo</a>'
        ) in html
        assert "javascript:alert(1)" not in html
        assert '<span class="ltr-token">org/bad</span>' in html
        assert re.search(
            r'data-label-key="col\.repo"[^>]*>\s*<span class="ltr-token">—</span>',
            html,
            re.S,
        )

    @patch("app.routes.admin.GCloudClient")
    def test_save_pools_blocks_removing_zone_with_active_vm_inflight_or_list_error(
        self, mock_gc_cls, client, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
        monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")

        store = PoolStore(local_path=str(tmp_path))
        gen = store.save_config(
            {
                "analytics_firestore_enabled": False,
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-proj-1",
                        "zones": ["asia-east2-a", "asia-east2-b"],
                        "weight": 100,
                        "enabled": True,
                    }
                ],
            }
        )
        csrf, _ = _login(client)

        # Case 1: Active VM in removed zone blocks save.
        mock_gc_cls.return_value.list_runner_instances.return_value = [
            {"name": "gcp-runner-p1-1111222233334444", "status": "RUNNING"}
        ]
        resp_vm = client.post(
            "/admin/pools/save",
            data={
                "csrf_token": csrf,
                "expected_generation": gen,
                "weight_p1": "100",
                "zones_p1": "asia-east2-a",
                "templates_p1": "",
            },
        )
        assert resp_vm.status_code == 302
        assert store.get_pool("p1", bypass_cache=True).zones == ["asia-east2-a", "asia-east2-b"]

        # Case 2: GCE list error fails closed.
        mock_gc_cls.return_value.list_runner_instances.side_effect = RuntimeError("compute 503")
        resp_err = client.post(
            "/admin/pools/save",
            data={
                "csrf_token": csrf,
                "expected_generation": gen,
                "weight_p1": "100",
                "zones_p1": "asia-east2-a",
                "templates_p1": "",
            },
        )
        assert resp_err.status_code == 302
        assert store.get_pool("p1", bypass_cache=True).zones == ["asia-east2-a", "asia-east2-b"]

        # Case 3: Inflight op in removed zone blocks save without even needing live VMs.
        mock_gc_cls.return_value.list_runner_instances.side_effect = None
        mock_gc_cls.return_value.list_runner_instances.return_value = []
        store.save_pending(
            {
                "inflight_ops": [
                    {"op_name": "op-z", "pool_key": "p1", "project_id": "example-proj-1", "zone": "asia-east2-b"}
                ],
                "queued_retries": [],
                "last_delivery_check_ts": 0,
                "last_full_sweep_ts": 0,
            }
        )
        resp_op = client.post(
            "/admin/pools/save",
            data={
                "csrf_token": csrf,
                "expected_generation": gen,
                "weight_p1": "100",
                "zones_p1": "asia-east2-a",
                "templates_p1": "",
            },
        )
        assert resp_op.status_code == 302
        assert store.get_pool("p1", bypass_cache=True).zones == ["asia-east2-a", "asia-east2-b"]

        # Case 4: Once drained, removing the zone succeeds.
        store.save_pending({"inflight_ops": [], "queued_retries": []})
        resp_ok = client.post(
            "/admin/pools/save",
            data={
                "csrf_token": csrf,
                "expected_generation": gen,
                "weight_p1": "100",
                "zones_p1": "asia-east2-a",
                "templates_p1": "",
            },
        )
        assert resp_ok.status_code == 302
        assert store.get_pool("p1", bypass_cache=True).zones == ["asia-east2-a"]

    @patch("app.routes.admin.remove_github_app_from_secret")
    @patch("app.routes.admin.GCloudClient")
    def test_remove_github_app_guards_live_gha_app_vms_and_ignores_legacy_unlabeled(
        self, mock_gc_cls, mock_remove_app, client, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
        monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        monkeypatch.setenv("GITHUB_APPS_SECRET", "github-apps-json")

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "analytics_firestore_enabled": False,
                "pools": [
                    {"key": "p1", "project_id": "example-proj-1", "zones": ["asia-east2-a"], "weight": 100, "enabled": True}
                ],
            }
        )
        store.save_pending({"inflight_ops": [], "queued_retries": []})
        csrf, _ = _login(client)

        # Live VM with matching gha-app label blocks removal with an active-VM flash message.
        mock_gc_cls.return_value.list_runner_instances.return_value = [
            {"name": "gcp-runner-p1-1", "labels": {"gha-app": "org_two"}}
        ]
        r_blocked = client.post("/admin/apps/org_two/remove?lang=en", data={"csrf_token": csrf})
        assert r_blocked.status_code == 302
        mock_remove_app.assert_not_called()
        with client.session_transaction() as sess:
            flashes = sess.get("_flashes") or []
        assert any("active runner VMs" in msg for _, msg in flashes)

        # Listing failure fails closed.
        mock_gc_cls.return_value.list_runner_instances.side_effect = RuntimeError("timeout")
        r_err = client.post("/admin/apps/org_two/remove", data={"csrf_token": csrf})
        assert r_err.status_code == 302
        mock_remove_app.assert_not_called()

        # Unlabeled legacy VM and VM for a different app do NOT block removal.
        mock_gc_cls.return_value.list_runner_instances.side_effect = None
        mock_gc_cls.return_value.list_runner_instances.return_value = [
            {"name": "gcp-runner-legacy-1", "labels": {"gha-runner": "gcp-std"}},
            {"name": "gcp-runner-p1-2", "labels": {"gha-app": "other-app"}},
        ]
        r_ok = client.post("/admin/apps/org_two/remove", data={"csrf_token": csrf})
        assert r_ok.status_code == 302
        mock_remove_app.assert_called_once_with("org_two")

    @patch("app.routes.admin.WebhookService")
    def test_trigger_reconcile_passes_bounded_duration(self, mock_ws_cls, client, monkeypatch, tmp_path):
        monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
        monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        mock_ws_cls.return_value.reconcile_queued_jobs.return_value = []
        csrf, _ = _login(client)

        resp = client.post("/admin/reconcile", data={"csrf_token": csrf})
        assert resp.status_code == 302
        mock_ws_cls.return_value.reconcile_queued_jobs.assert_called_once_with(
            force_sweep=True, max_duration_seconds=25.0, interactive=True
        )

    @patch("app.routes.admin.GCloudClient")
    def test_remove_pool_route_archives_first_blocks_on_pending_then_removes(
        self, mock_gc_cls, client, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("ADMIN_PASSWORD", "strong-admin-password-123")
        monkeypatch.setenv("POOL_CONFIG_PATH", str(tmp_path))
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "analytics_firestore_enabled": False,
                "pools": [
                    {"key": "p1", "project_id": "example-proj-1", "zones": ["asia-east2-a"], "weight": 100, "enabled": True}
                ],
            }
        )
        store.save_pending({"inflight_ops": [], "queued_retries": []})
        mock_gc_cls.return_value.list_runner_instances.return_value = []
        csrf, _ = _login(client)

        # First POST archives an active pool even when 0 VMs are running.
        r1 = client.post("/admin/pools/p1/remove", data={"csrf_token": csrf})
        assert r1.status_code == 302
        p1 = store.get_pool("p1", bypass_cache=True)
        assert p1 is not None and p1.archived is True and p1.enabled is False

        # While an inflight op references the pool, second POST keeps it archived.
        store.save_pending(
            {
                "inflight_ops": [{"op_name": "op-1", "pool_key": "p1", "project_id": "example-proj-1"}],
                "queued_retries": [],
            }
        )
        r2 = client.post("/admin/pools/p1/remove", data={"csrf_token": csrf})
        assert r2.status_code == 302
        assert store.get_pool("p1", bypass_cache=True) is not None

        # Once drained, removing the archived pool hard-deletes it.
        store.save_pending({"inflight_ops": [], "queued_retries": []})
        r3 = client.post("/admin/pools/p1/remove", data={"csrf_token": csrf})
        assert r3.status_code == 302
        assert store.get_pool("p1", bypass_cache=True) is None

    def test_preflight_matches_dotted_allowed_template_against_sanitized_gce_template(self):
        from app.routes.admin import _run_pool_preflight

        gc = Mock()
        gc.get_project_quotas.return_value = {"cpus_all_regions": (2, 24), "ssd_total_gb": (20, 500)}
        gc.list_templates.return_value = [
            {"name": "gcp-ubuntu-24-04-20260101000001"},
        ]
        gc.list_runner_instances.return_value = []

        res = _run_pool_preflight(
            gc,
            project_id="example-proj-1",
            zones=["asia-east2-a"],
            allowed_templates=["gcp-ubuntu-24.04"],
        )
        assert res["ok"] is True
        assert res["checks"]["templates"]["ok"] is True
