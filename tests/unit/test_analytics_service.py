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

    def test_get_summary_folds_pair_and_completed_job_identity_overrides_created(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        session = MagicMock()
        session.request.return_value = _mock_resp(
            200,
            [
                {
                    "document": {
                        "name": "doc-completed",
                        "fields": {
                            "pool_key": {"stringValue": "p2"},
                            "project_id": {"stringValue": "example-p2"},
                            "zone": {"stringValue": ""},
                            "template": {"stringValue": "gcp-std"},
                            "repo": {"stringValue": "org/actual-repo"},
                            "app_key": {"stringValue": "org"},
                            "runner_name": {"stringValue": "gcp-runner-p2-abcd1234abcd1234"},
                            "outcome": {"stringValue": "completed"},
                            "created_at": {"stringValue": "2026-12-19T11:54:35Z"},
                            "job_id": {"integerValue": "101"},
                            "run_id": {"integerValue": "201"},
                            "job_url": {
                                "stringValue": "https://github.com/org/actual-repo/actions/runs/201/job/101"
                            },
                            "job_started_at": {"stringValue": "2026-12-19T11:50:05Z"},
                            "job_completed_at": {"stringValue": "2026-12-19T11:54:30Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "doc-created",
                        "fields": {
                            "pool_key": {"stringValue": "p2"},
                            "project_id": {"stringValue": "example-p2"},
                            "zone": {"stringValue": "asia-east2-a"},
                            "template": {"stringValue": "gcp-std"},
                            "repo": {"stringValue": "org/trigger-repo"},
                            "app_key": {"stringValue": "org"},
                            "runner_name": {"stringValue": "gcp-runner-p2-abcd1234abcd1234"},
                            "outcome": {"stringValue": "created"},
                            "created_at": {"stringValue": "2026-12-19T11:50:00Z"},
                            "job_id": {"integerValue": "100"},
                            "run_id": {"integerValue": "200"},
                            "job_url": {
                                "stringValue": "https://github.com/org/trigger-repo/actions/runs/200/job/100"
                            },
                        },
                    }
                },
                {
                    "document": {
                        "name": "doc-completed-dup",
                        "fields": {
                            "pool_key": {"stringValue": "p-dup"},
                            "runner_name": {"stringValue": "gcp-runner-p2-abcd1234abcd1234"},
                            "outcome": {"stringValue": "completed"},
                            "repo": {"stringValue": "org/late-duplicate"},
                            "created_at": {"stringValue": "2026-12-19T11:54:40Z"},
                            "job_id": {"integerValue": "102"},
                        },
                    }
                },
            ],
        )
        with patch.object(GCloudClient, "_get_session", return_value=session):
            summary = AnalyticsService().get_summary(limit=10)

        assert len(summary["recent"]) == 1
        item = summary["recent"][0]
        assert item["outcome"] == "completed"
        assert item["created_at"] == "2026-12-19T11:50:00Z"
        assert item["completed_at"] == "2026-12-19T11:54:35Z"
        assert item["duration_seconds"] == 275
        assert item["duration_text"] == "04:35"
        assert item["repo"] == "org/actual-repo"
        assert item["job_id"] == 101
        assert item["run_id"] == 201
        assert item["job_url"] == "https://github.com/org/actual-repo/actions/runs/201/job/101"
        assert item["template"] == "gcp-std"
        assert item["app_key"] == "org"
        assert item["zone"] == "asia-east2-a"
        assert len(summary["by_pool"]) == 1
        assert summary["by_pool"][0]["created"] == 1
        assert summary["by_pool"][0]["completed"] == 1

    def test_get_summary_completed_identity_without_repo_clears_trigger_repo(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        session = MagicMock()
        session.request.return_value = _mock_resp(
            200,
            [
                {
                    "document": {
                        "name": "doc-created",
                        "fields": {
                            "pool_key": {"stringValue": "p2"},
                            "runner_name": {"stringValue": "gcp-runner-p2-3333"},
                            "outcome": {"stringValue": "created"},
                            "repo": {"stringValue": "org/trigger-repo"},
                            "created_at": {"stringValue": "2026-12-19T10:00:00Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "doc-completed",
                        "fields": {
                            "pool_key": {"stringValue": "p2"},
                            "runner_name": {"stringValue": "gcp-runner-p2-3333"},
                            "outcome": {"stringValue": "completed"},
                            "job_id": {"integerValue": "301"},
                            "run_id": {"integerValue": "302"},
                            "job_url": {
                                "stringValue": "https://github.com/org/actual-repo/actions/runs/302/job/301"
                            },
                            "created_at": {"stringValue": "2026-12-19T10:05:00Z"},
                        },
                    }
                },
            ],
        )
        with patch.object(GCloudClient, "_get_session", return_value=session):
            summary = AnalyticsService().get_summary(limit=10)

        assert len(summary["recent"]) == 1
        item = summary["recent"][0]
        assert item["repo"] == ""
        assert item["job_url"] == "https://github.com/org/actual-repo/actions/runs/302/job/301"
        assert item["job_id"] == 301

    def test_get_summary_failed_outcome_uses_failed_reason(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        session = MagicMock()
        session.request.return_value = _mock_resp(
            200,
            [
                {
                    "document": {
                        "name": "doc-created",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "gcp-runner-p1-f1"},
                            "outcome": {"stringValue": "created"},
                            "created_at": {"stringValue": "2026-12-18T10:00:00Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "doc-failed",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "gcp-runner-p1-f1"},
                            "outcome": {"stringValue": "failed"},
                            "reason": {"stringValue": "RATE_LIMIT"},
                            "zone": {"stringValue": "asia-east2-a"},
                            "template": {"stringValue": "gcp-mid"},
                            "repo": {"stringValue": "org/failed-repo"},
                            "app_key": {"stringValue": "org"},
                            "created_at": {"stringValue": "2026-12-18T10:01:00Z"},
                        },
                    }
                },
            ],
        )
        with patch.object(GCloudClient, "_get_session", return_value=session):
            summary = AnalyticsService().get_summary(limit=10)

        assert len(summary["recent"]) == 1
        item = summary["recent"][0]
        assert item["outcome"] == "failed"
        assert item["reason"] == "RATE_LIMIT"
        assert item["zone"] == "asia-east2-a"
        assert item["template"] == "gcp-mid"
        assert item["repo"] == "org/failed-repo"
        assert item["app_key"] == "org"
        assert item["duration_seconds"] is None
        assert summary["by_pool"][0]["created"] == 1
        assert summary["by_pool"][0]["failed"] == 1

    def test_get_summary_completed_precedes_failed(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        session = MagicMock()
        session.request.return_value = _mock_resp(
            200,
            [
                {
                    "document": {
                        "name": "doc-failed",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "gcp-runner-p1-f2"},
                            "outcome": {"stringValue": "failed"},
                            "reason": {"stringValue": "STOCKOUT"},
                            "created_at": {"stringValue": "2026-12-18T10:01:00Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "doc-completed",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "gcp-runner-p1-f2"},
                            "outcome": {"stringValue": "completed"},
                            "created_at": {"stringValue": "2026-12-18T10:02:00Z"},
                        },
                    }
                },
            ],
        )
        with patch.object(GCloudClient, "_get_session", return_value=session):
            summary = AnalyticsService().get_summary(limit=10)

        assert len(summary["recent"]) == 1
        item = summary["recent"][0]
        assert item["outcome"] == "completed"
        assert item["reason"] == ""
        assert item["created_at"] == ""
        assert item["completed_at"] == "2026-12-18T10:02:00Z"
        assert item["duration_seconds"] is None
        assert summary["by_pool"][0]["failed"] == 1
        assert summary["by_pool"][0]["completed"] == 1

    def test_get_summary_invalid_and_reversed_timestamps(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        session = MagicMock()
        session.request.return_value = _mock_resp(
            200,
            [
                {
                    "document": {
                        "name": "bad-created",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "gcp-runner-r-bad"},
                            "outcome": {"stringValue": "created"},
                            "created_at": {"stringValue": "not-a-date"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "bad-completed",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "gcp-runner-r-bad"},
                            "outcome": {"stringValue": "completed"},
                            "created_at": {"stringValue": "not-a-date"},
                            "job_started_at": {"stringValue": "2026-12-19T11:50:00Z"},
                            "job_completed_at": {"stringValue": "2026-12-19T11:54:00Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "rev-created",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "gcp-runner-r-rev"},
                            "outcome": {"stringValue": "created"},
                            "created_at": {"stringValue": "2026-12-19T12:00:00Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "rev-completed",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "gcp-runner-r-rev"},
                            "outcome": {"stringValue": "completed"},
                            "created_at": {"stringValue": "2026-12-19T11:00:00Z"},
                        },
                    }
                },
            ],
        )
        with patch.object(GCloudClient, "_get_session", return_value=session):
            summary = AnalyticsService().get_summary(limit=10)

        assert len(summary["recent"]) == 2
        assert summary["recent"][0]["runner_name"] == "gcp-runner-r-rev"
        assert summary["recent"][0]["duration_seconds"] == 0
        assert summary["recent"][0]["duration_text"] == "00:00"
        assert summary["recent"][1]["runner_name"] == "gcp-runner-r-bad"
        assert summary["recent"][1]["created_at"] == ""
        assert summary["recent"][1]["completed_at"] == ""
        assert summary["recent"][1]["duration_seconds"] is None
        assert summary["recent"][1]["duration_text"] == ""

    def test_get_summary_failover_precedence_dedupes_and_clears_duration(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        session = MagicMock()
        session.request.return_value = _mock_resp(
            200,
            [
                {
                    "document": {
                        "name": "doc-created",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "gcp-runner-p1-1111"},
                            "outcome": {"stringValue": "created"},
                            "repo": {"stringValue": "org/repo"},
                            "job_id": {"integerValue": "1"},
                            "run_id": {"integerValue": "2"},
                            "job_url": {"stringValue": "https://github.com/org/repo/actions/runs/2/job/1"},
                            "created_at": {"stringValue": "2026-12-18T10:00:00Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "doc-created-dup",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "gcp-runner-p1-1111"},
                            "outcome": {"stringValue": "created"},
                            "created_at": {"stringValue": "2026-12-18T10:00:01Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "doc-failover",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "gcp-runner-p1-1111"},
                            "outcome": {"stringValue": "failover"},
                            "reason": {"stringValue": "QUOTA_EXCEEDED"},
                            "job_url": {"stringValue": "javascript:alert(1)"},
                            "created_at": {"stringValue": "2026-12-18T10:00:02Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "doc-failover-dup",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "gcp-runner-p1-1111"},
                            "outcome": {"stringValue": "failover"},
                            "reason": {"stringValue": "OTHER"},
                            "created_at": {"stringValue": "2026-12-18T10:00:03Z"},
                        },
                    }
                },
            ],
        )
        with patch.object(GCloudClient, "_get_session", return_value=session):
            summary = AnalyticsService().get_summary(limit=10)

        assert len(summary["recent"]) == 1
        item = summary["recent"][0]
        assert item["outcome"] == "failover"
        assert item["reason"] == "QUOTA_EXCEEDED"
        assert item["created_at"] == "2026-12-18T10:00:00Z"
        assert item["job_url"] == "https://github.com/org/repo/actions/runs/2/job/1"
        assert item["duration_seconds"] is None
        assert item["duration_text"] == ""
        assert summary["by_pool"][0]["created"] == 1
        assert summary["by_pool"][0]["failover"] == 1

    def test_get_summary_orphan_completion_uses_job_timestamps_and_drops_bad_url(self, monkeypatch):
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
                            "runner_name": {"stringValue": "gcp-runner-p2-2222"},
                            "outcome": {"stringValue": "completed"},
                            "repo": {"stringValue": "org/repo"},
                            "job_url": {"stringValue": "javascript:alert(1)"},
                            "job_started_at": {"stringValue": "2026-12-19T11:50:00Z"},
                            "job_completed_at": {"stringValue": "2026-12-19T11:54:00Z"},
                            "created_at": {"stringValue": "2026-12-19T12:00:00Z"},
                        },
                    }
                },
            ],
        )
        with patch.object(GCloudClient, "_get_session", return_value=session):
            summary = AnalyticsService().get_summary(limit=10)

        assert len(summary["recent"]) == 1
        item = summary["recent"][0]
        assert item["created_at"] == "2026-12-19T11:50:00Z"
        assert item["completed_at"] == "2026-12-19T12:00:00Z"
        assert item["duration_seconds"] == 240
        assert item["duration_text"] == "04:00"
        assert item["job_url"] == ""

    def test_get_summary_keeps_legacy_events_without_runner_name_separate(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        session = MagicMock()
        session.request.return_value = _mock_resp(
            200,
            [
                {
                    "document": {
                        "name": "doc-a",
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
                        "name": "doc-b",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "outcome": {"stringValue": "failover"},
                            "reason": {"stringValue": "STOCKOUT"},
                            "repo": {"stringValue": "org/b"},
                            "created_at": {"stringValue": "2026-12-18T10:05:00Z"},
                        },
                    }
                },
            ],
        )
        with patch.object(GCloudClient, "_get_session", return_value=session):
            summary = AnalyticsService().get_summary(limit=10)

        assert len(summary["recent"]) == 2
        assert summary["recent"][0]["outcome"] == "failover"
        assert summary["recent"][0]["repo"] == "org/b"
        assert summary["recent"][1]["outcome"] == "created"
        assert summary["recent"][1]["repo"] == "org/a"
        assert summary["by_pool"][0]["created"] == 1
        assert summary["by_pool"][0]["failover"] == 1

    def test_get_summary_sorts_by_start_and_limits_after_folding(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        session = MagicMock()
        session.request.return_value = _mock_resp(
            200,
            [
                {
                    "document": {
                        "name": "r1-created",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "gcp-runner-r1"},
                            "outcome": {"stringValue": "created"},
                            "created_at": {"stringValue": "2026-12-18T09:00:00Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "r1-completed",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "gcp-runner-r1"},
                            "outcome": {"stringValue": "completed"},
                            "created_at": {"stringValue": "2026-12-18T10:00:00Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "r2-created",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "gcp-runner-r2"},
                            "outcome": {"stringValue": "created"},
                            "created_at": {"stringValue": "2026-12-18T10:30:00Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "r3-created",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "gcp-runner-r3"},
                            "outcome": {"stringValue": "created"},
                            "created_at": {"stringValue": "2026-12-18T08:00:00Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "orphan-completed",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "gcp-runner-orphan"},
                            "outcome": {"stringValue": "completed"},
                            "created_at": {"stringValue": "2026-12-18T12:00:00Z"},
                        },
                    }
                },
            ],
        )
        with patch.object(GCloudClient, "_get_session", return_value=session):
            summary = AnalyticsService().get_summary(limit=2)

        assert len(summary["recent"]) == 2
        assert summary["recent"][0]["runner_name"] == "gcp-runner-r2"
        assert summary["recent"][1]["runner_name"] == "gcp-runner-r1"
        assert summary["recent"][1]["outcome"] == "completed"
        assert summary["recent"][1]["duration_seconds"] == 3600
        assert summary["recent"][1]["duration_text"] == "1:00:00"

    def test_get_summary_sorts_same_start_by_completed_desc(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        session = MagicMock()
        session.request.return_value = _mock_resp(
            200,
            [
                {
                    "document": {
                        "name": "a-created",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "runner-a"},
                            "outcome": {"stringValue": "created"},
                            "created_at": {"stringValue": "2026-12-19T10:00:00Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "a-completed",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "runner-a"},
                            "outcome": {"stringValue": "completed"},
                            "created_at": {"stringValue": "2026-12-19T10:05:00Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "b-created",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "runner-b"},
                            "outcome": {"stringValue": "created"},
                            "created_at": {"stringValue": "2026-12-19T10:00:00Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "b-completed",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "runner-b"},
                            "outcome": {"stringValue": "completed"},
                            "created_at": {"stringValue": "2026-12-19T10:10:00Z"},
                        },
                    }
                },
            ],
        )
        with patch.object(GCloudClient, "_get_session", return_value=session):
            summary = AnalyticsService().get_summary(limit=10)

        assert summary["recent"][0]["runner_name"] == "runner-b"
        assert summary["recent"][1]["runner_name"] == "runner-a"

    def test_get_summary_keeps_failover_attempt_separate_from_succeeded_dispatch(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-ctrl")
        session = MagicMock()
        session.request.return_value = _mock_resp(
            200,
            [
                {
                    "document": {
                        "name": "attempt-failover",
                        "fields": {
                            "pool_key": {"stringValue": "p1"},
                            "runner_name": {"stringValue": "runner-attempt-1"},
                            "outcome": {"stringValue": "failover"},
                            "reason": {"stringValue": "QUOTA_EXCEEDED"},
                            "job_id": {"integerValue": "700"},
                            "created_at": {"stringValue": "2026-12-19T10:00:00Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "attempt-created",
                        "fields": {
                            "pool_key": {"stringValue": "p2"},
                            "runner_name": {"stringValue": "runner-attempt-2"},
                            "outcome": {"stringValue": "created"},
                            "job_id": {"integerValue": "700"},
                            "created_at": {"stringValue": "2026-12-19T10:00:05Z"},
                        },
                    }
                },
                {
                    "document": {
                        "name": "attempt-completed",
                        "fields": {
                            "pool_key": {"stringValue": "p2"},
                            "runner_name": {"stringValue": "runner-attempt-2"},
                            "outcome": {"stringValue": "completed"},
                            "job_id": {"integerValue": "700"},
                            "created_at": {"stringValue": "2026-12-19T10:02:05Z"},
                        },
                    }
                },
            ],
        )
        with patch.object(GCloudClient, "_get_session", return_value=session):
            summary = AnalyticsService().get_summary(limit=10)

        assert len(summary["recent"]) == 2
        assert summary["recent"][0]["runner_name"] == "runner-attempt-2"
        assert summary["recent"][0]["outcome"] == "completed"
        assert summary["recent"][0]["duration_seconds"] == 120
        assert summary["recent"][1]["runner_name"] == "runner-attempt-1"
        assert summary["recent"][1]["outcome"] == "failover"
