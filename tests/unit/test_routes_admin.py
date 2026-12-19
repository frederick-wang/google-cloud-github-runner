import re
from unittest.mock import Mock, patch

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
        assert b"Analytics: On" in r2.data
        assert store.is_analytics_enabled() is True
