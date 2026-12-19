from unittest.mock import MagicMock, patch

from app.clients.gcloud_client import GCloudClient
from app.services.analytics_service import AnalyticsService, PRUNE_EVERY_N_WRITES


def _mock_resp(code=200, data=None, text=""):
    r = MagicMock()
    r.status_code = code
    r.text = text
    r.json.return_value = data if data is not None else {}
    return r


class TestAnalyticsService:
    def test_probe_database_ready_and_missing(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        monkeypatch.setenv("GOOGLE_CLOUD_ZONE", "asia-east2-a")
        session = MagicMock()

        session.request.return_value = _mock_resp(200, {"documents": []})
        with patch.object(GCloudClient, "_get_session", return_value=session):
            ok, msg = AnalyticsService().probe_database()
        assert ok is True and msg == ""

        session.request.return_value = _mock_resp(404, {}, text="Database not found")
        with patch.object(GCloudClient, "_get_session", return_value=session):
            ok, msg = AnalyticsService().probe_database(service_account_email="mgr@example-ctrl.iam.gserviceaccount.com")
        assert ok is False
        assert "gcloud services enable firestore.googleapis.com --project=example-ctrl" in msg
        assert "gcloud firestore databases describe --database='(default)' --project=example-ctrl" in msg
        assert (
            "gcloud firestore databases create --database='(default)' "
            "--project=example-ctrl --location=asia-east2 --type=firestore-native"
        ) in msg
        assert "roles/datastore.user" in msg

    def test_record_event_and_ordinary_delete_pruning(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        AnalyticsService._write_counter = 0
        session = MagicMock()
        session.request.return_value = _mock_resp(
            200,
            {"name": "projects/example-ctrl/databases/(default)/documents/runner_events/1"},
        )

        with patch.object(GCloudClient, "_get_session", return_value=session):
            assert AnalyticsService().record_event({"pool_key": "p1", "outcome": "created", "repo": "org/repo"}) is True

        method, url = session.request.call_args.args
        assert method == "POST"
        assert url.endswith("/databases/(default)/documents/runner_events")
        fields = session.request.call_args.kwargs["json"]["fields"]
        assert fields["pool_key"] == {"stringValue": "p1"}
        assert fields["outcome"] == {"stringValue": "created"}
        assert AnalyticsService._write_counter == 1

        # Prune deletes documents beyond max_events via ordinary REST DELETE.
        session.request.reset_mock()
        session.request.side_effect = [
            _mock_resp(
                200,
                [
                    {"document": {"name": "projects/example-ctrl/databases/(default)/documents/runner_events/old1"}},
                    {"document": {"name": "projects/example-ctrl/databases/(default)/documents/runner_events/old2"}},
                ],
            ),
            _mock_resp(200, {}),
            _mock_resp(200, {}),
        ]
        AnalyticsService._write_counter = PRUNE_EVERY_N_WRITES
        with patch.object(GCloudClient, "_get_session", return_value=session):
            deleted = AnalyticsService().maybe_prune(max_events=500)
        assert deleted == 2
        assert AnalyticsService._write_counter == 0
        assert session.request.call_args_list[1].args[0] == "DELETE"
        assert session.request.call_args_list[2].args[0] == "DELETE"

    def test_get_summary_aggregates_by_pool(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        session = MagicMock()
        session.request.return_value = _mock_resp(
            200,
            [
                {
                    "document": {
                        "name": "doc1",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "outcome": {"stringValue": "created"},
                            "repo": {"stringValue": "org/a"},
                            "created_at": {"stringValue": "2026-12-18T10:00:00Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "doc2",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "outcome": {"stringValue": "failover"},
                            "reason": {"stringValue": "QUOTA_EXCEEDED"},
                            "created_at": {"stringValue": "2026-12-18T10:05:00Z"},
                        },
                    }
                },
            ],
        )
        with patch.object(GCloudClient, "_get_session", return_value=session):
            summary = AnalyticsService().get_summary(limit=10)

        assert len(summary["by_pool"]) == 1
        assert summary["by_pool"][0]["pool_key"] == "p1"
        assert summary["by_pool"][0]["created"] == 1
        assert summary["by_pool"][0]["failover"] == 1
        assert len(summary["recent"]) == 2

    def test_get_summary_backfills_completed_template_and_repo_by_runner_name(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        session = MagicMock()
        session.request.return_value = _mock_resp(
            200,
            [
                {
                    "document": {
                        "name": "doc-done",
                        "fields": {
                            "pool_key": {"stringValue": "p2"},
                            "zone": {"stringValue": "asia-east2-a"},
                            "runner_name": {"stringValue": "gcp-runner-p2-abcd1234abcd1234"},
                            "outcome": {"stringValue": "completed"},
                            "created_at": {"stringValue": "2026-12-19T11:54:35Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "doc-create",
                        "fields": {
                            "pool_key": {"stringValue": "p2"},
                            "zone": {"stringValue": "asia-east2-a"},
                            "template": {"stringValue": "gcp-std"},
                            "repo": {"stringValue": "org/app"},
                            "app_key": {"stringValue": "org"},
                            "runner_name": {"stringValue": "gcp-runner-p2-abcd1234abcd1234"},
                            "outcome": {"stringValue": "created"},
                            "created_at": {"stringValue": "2026-12-19T11:49:42Z"},
                        },
                    }
                },
            ],
        )
        with patch.object(GCloudClient, "_get_session", return_value=session):
            summary = AnalyticsService().get_summary(limit=10)

        done_event = summary["recent"][0]
        assert done_event["outcome"] == "completed"
        assert done_event["template"] == "gcp-std"
        assert done_event["repo"] == "org/app"
        assert done_event["app_key"] == "org"
