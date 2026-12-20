import logging
from unittest.mock import MagicMock, patch

import pytest

from app.clients.gcloud_client import (
    COMPUTE_API_BASE,
    GCEApiError,
    GCloudClient,
    TemplateRef,
    sanitize_label_value,
)


def _mock_response(status_code=200, json_data=None, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    if json_data is None:
        resp.content = b""
        resp.json.return_value = {}
    else:
        resp.content = b"{}"
        resp.json.return_value = json_data
    return resp


@pytest.fixture
def mock_env_vars(monkeypatch):
    """Set up mock environment variables for GCloud client."""
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GOOGLE_CLOUD_ZONE", "us-central1-a")


@pytest.fixture
def mock_session():
    """Patch GCloudClient._get_session to return a mock AuthorizedSession."""
    session = MagicMock()
    with patch.object(GCloudClient, "_get_session", return_value=session):
        yield session


class TestGCloudClient:
    def test_init_with_env_vars(self, mock_env_vars):
        """GCloudClient reads default project/zone without touching ADC eagerly."""
        client = GCloudClient()

        assert client.project_id == "test-project"
        assert client.zone == "us-central1-a"
        assert client.region == "us-central1"

    def test_init_default_zone(self, monkeypatch):
        """GCloudClient defaults to us-central1-a when GOOGLE_CLOUD_ZONE is unset."""
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
        monkeypatch.delenv("GOOGLE_CLOUD_ZONE", raising=False)

        client = GCloudClient()

        assert client.zone == "us-central1-a"
        assert client.region == "us-central1"

    def test_init_missing_project_id(self):
        """GCloudClient allows missing GOOGLE_CLOUD_PROJECT on init."""
        with patch.dict("os.environ", {}, clear=True):
            client = GCloudClient()
            assert client.project_id is None

    def test_sanitize_label_value(self):
        """Dots and uppercase characters are sanitized for GCE label compatibility."""
        assert sanitize_label_value("MyOrg/site.github.io") == "myorg-site-github-io"
        assert sanitize_label_value("gcp-ubuntu-24.04") == "gcp-ubuntu-24-04"
        assert sanitize_label_value("...") == "unknown"

    def test_find_template_picks_newest_and_caches(self, mock_env_vars, mock_session):
        """Multiple timestamped templates are sorted newest-first and cached."""
        mock_session.request.return_value = _mock_response(
            200,
            {
                "items": [
                    {"name": "other-template", "selfLink": "https://example/other"},
                    {
                        "name": "gcp-ubuntu-24-04-20260101000001",
                        "selfLink": f"{COMPUTE_API_BASE}/projects/test-project/regions/us-central1/instanceTemplates/old",
                        "creationTimestamp": "2026-01-01T00:00:01Z",
                    },
                    {
                        "name": "gcp-ubuntu-24-04-20260102000002",
                        "selfLink": f"{COMPUTE_API_BASE}/projects/test-project/regions/us-central1/instanceTemplates/new",
                        "creationTimestamp": "2026-01-02T00:00:02Z",
                    },
                ]
            },
        )

        client = GCloudClient()
        first = client.find_template("gcp-ubuntu-24.04")
        second = client.find_template("gcp-ubuntu-24.04")

        assert first == second
        assert first.name == "gcp-ubuntu-24-04-20260102000002"
        assert first.self_link.endswith("/new")
        mock_session.request.assert_called_once()

    def test_find_template_not_found(self, mock_env_vars, mock_session):
        """Returns None when template list succeeds with no matching name."""
        mock_session.request.return_value = _mock_response(
            200, {"items": [{"name": "other-template", "selfLink": "https://example/other"}]}
        )

        client = GCloudClient()
        assert client.find_template("non-existent") is None

    def test_find_template_propagates_permission_error(self, mock_env_vars, mock_session):
        """403 permission errors are raised instead of swallowed into None."""
        mock_session.request.return_value = _mock_response(
            403,
            {
                "error": {
                    "message": "Required compute.instanceTemplates.list permission",
                    "errors": [{"reason": "forbidden"}],
                }
            },
        )

        client = GCloudClient()
        with pytest.raises(GCEApiError) as exc_info:
            client.find_template("gcp-mid")
        assert exc_info.value.status_code == 403

    def test_create_runner_instance_rest_params_and_sanitized_labels(self, mock_env_vars, mock_session):
        """sourceInstanceTemplate goes in query params and dotted repo labels are sanitized."""
        mock_session.request.return_value = _mock_response(200, {"name": "operation-123", "status": "RUNNING"})

        template = TemplateRef(
            name="gcp-ubuntu-24-04-12345678901234",
            self_link=f"{COMPUTE_API_BASE}/projects/test-project/regions/us-central1/"
            "instanceTemplates/gcp-ubuntu-24-04-12345678901234",
        )
        client = GCloudClient()
        name = client.new_instance_name(template)
        result = client.create_runner_instance(
            "fake-jit-config",
            template,
            name,
            instance_label="Example.Org/My.Site",
            runner_label="gcp-ubuntu-24.04",
            request_id="req-uuid-1",
        )

        assert result == name
        assert client.last_operation_name == "operation-123"
        assert name.startswith("gcp-runner-")
        assert not name.startswith("gcp-runner-dependabot-")

        args, kwargs = mock_session.request.call_args
        assert args[0] == "POST"
        assert args[1] == f"{COMPUTE_API_BASE}/projects/test-project/zones/us-central1-a/instances"
        assert kwargs["params"] == {
            "sourceInstanceTemplate": template.self_link,
            "requestId": "req-uuid-1",
        }
        body = kwargs["json"]
        assert "sourceInstanceTemplate" not in body
        assert body["name"] == name
        assert body["labels"] == {
            "gha-owner": "example-org",
            "gha-repo": "my-site",
            "gha-runner": "gcp-ubuntu-24-04",
        }
        startup = body["metadata"]["items"][0]["value"]
        assert startup == "cd /actions-runner && sudo -u runner ./run.sh --jitconfig fake-jit-config"

    def test_create_runner_instance_wait_for_operation_quota_error(self, mock_env_vars, mock_session):
        """wait_for_operation calls /wait and raises GCEApiError with is_quota_exceeded."""
        mock_session.request.side_effect = [
            _mock_response(200, {"name": "op-quota", "status": "RUNNING"}),
            _mock_response(
                200,
                {
                    "name": "op-quota",
                    "status": "DONE",
                    "httpErrorStatusCode": 403,
                    "error": {
                        "errors": [{"code": "QUOTA_EXCEEDED", "message": "Quota CPUS_ALL_REGIONS exceeded"}]
                    },
                },
            ),
        ]

        template = TemplateRef(name="gcp-mid-20260101000001", self_link="https://example/tpl")
        client = GCloudClient()
        with pytest.raises(GCEApiError) as exc_info:
            client.create_runner_instance("jit", template, "gcp-runner-abc", wait_for_operation=True)
        assert exc_info.value.is_quota_exceeded is True
        assert mock_session.request.call_count == 2
        assert mock_session.request.call_args_list[1].args[1].endswith("/operations/op-quota/wait")

    def test_new_instance_name_variants(self):
        """Supports standard, dependabot, and pool_key-encoded runner names."""
        std = TemplateRef(name="gcp-mid-12345678901234", self_link="https://example/std")
        dep = TemplateRef(name="dependabot-12345678901234", self_link="https://example/dep")

        assert GCloudClient.new_instance_name(dep).startswith("gcp-runner-dependabot-")
        pooled_std = GCloudClient.new_instance_name(std, pool_key="poola")
        pooled_dep = GCloudClient.new_instance_name(dep, pool_key="poola")
        assert pooled_std.startswith("gcp-runner-poola-") and len(pooled_std) == len("gcp-runner-poola-") + 16
        assert pooled_dep.startswith("gcp-runner-dependabot-poola-")
        assert len(pooled_dep) <= 63

        with pytest.raises(ValueError):
            GCloudClient.new_instance_name(std, pool_key="dependabot")

    def test_delete_runner_instance_and_404_tolerance(self, mock_env_vars, mock_session):
        """Delete calls REST DELETE and treats 404 as clean success when ignore_not_found=True."""
        mock_session.request.return_value = _mock_response(200, {"name": "del-op-1"})
        client = GCloudClient()
        assert client.delete_runner_instance("gcp-runner-123") is True
        args, _ = mock_session.request.call_args
        assert args[0] == "DELETE"
        assert args[1] == f"{COMPUTE_API_BASE}/projects/test-project/zones/us-central1-a/instances/gcp-runner-123"

        mock_session.request.return_value = _mock_response(
            404, {"error": {"message": "not found", "errors": [{"reason": "notFound"}]}}
        )
        assert client.delete_runner_instance("gcp-runner-missing") is False

        with pytest.raises(GCEApiError) as exc_info:
            client.delete_runner_instance("gcp-runner-missing", ignore_not_found=False)
        assert exc_info.value.is_not_found is True

    def test_list_runner_status_counts_and_quotas(self, mock_env_vars, mock_session):
        """Splits booting vs running VMs and extracts global/regional quotas."""
        mock_session.request.return_value = _mock_response(
            200,
            {
                "items": [
                    {"name": "gcp-runner-1", "status": "PROVISIONING", "labels": {"gha-runner": "gcp-mid"}},
                    {"name": "gcp-runner-2", "status": "RUNNING", "labels": {"gha-runner": "gcp-mid"}},
                    {"name": "gcp-runner-3", "status": "TERMINATED", "labels": {"gha-runner": "gcp-mid"}},
                    {"name": "other-vm", "status": "RUNNING", "labels": {"gha-runner": "gcp-mid"}},
                ]
            },
        )
        client = GCloudClient()
        booting, running = client.list_runner_status_counts()
        assert booting == {"gcp-mid": 1}
        assert running == {"gcp-mid": 1}
        assert client.list_runner_template_counts() == {"gcp-mid": 2}

        mock_session.request.side_effect = [
            _mock_response(200, {"quotas": [{"metric": "CPUS_ALL_REGIONS", "usage": 12.0, "limit": 64.0}]}),
            _mock_response(
                200,
                {
                    "quotas": [
                        {"metric": "CPUS", "usage": 12.0, "limit": 100.0},
                        {"metric": "SSD_TOTAL_GB", "usage": 150.0, "limit": 2000.0},
                        {"metric": "INSTANCES", "usage": 3.0, "limit": 32.0},
                    ]
                },
            ),
        ]
        quotas = client.get_project_quotas()
        assert quotas["cpus_all_regions"] == (12.0, 64.0)
        assert quotas["ssd_total_gb"] == (150.0, 2000.0)
        assert quotas["instances"] == (3.0, 32.0)

    def test_get_zone_operation(self, mock_env_vars, mock_session):
        """Parses operation status and async stockout errors cleanly."""
        mock_session.request.return_value = _mock_response(
            200,
            {
                "name": "op-1",
                "status": "DONE",
                "error": {"errors": [{"code": "ZONE_RESOURCE_POOL_EXHAUSTED", "message": "stockout"}]},
            },
        )
        client = GCloudClient()
        op = client.get_zone_operation("op-1")
        assert op["status"] == "DONE"
        assert op["error"].is_stockout is True


class TestGCloudClientDeliveryIdLogging:
    """Tests to verify that delivery_id is logged in GCloudClient methods."""

    def test_create_runner_instance_logs_delivery_id(self, mock_env_vars, mock_session, caplog):
        mock_session.request.return_value = _mock_response(200, {"name": "operation-123"})
        template = TemplateRef(name="gcp-ubuntu-24-04-12345678901234", self_link="https://example/tpl")
        client = GCloudClient()

        with caplog.at_level(logging.INFO, logger="app.clients.gcloud_client"):
            client.create_runner_instance(
                "fake-jit-config", template, "gcp-runner-abc", delivery_id="gce-create-delivery-001"
            )

        delivery_logs = [r for r in caplog.records if "gce-create-delivery-001" in r.message]
        assert len(delivery_logs) >= 2

    def test_delete_runner_instance_logs_delivery_id(self, mock_env_vars, mock_session, caplog):
        mock_session.request.return_value = _mock_response(200, {"name": "delete-operation-123"})
        client = GCloudClient()

        with caplog.at_level(logging.INFO, logger="app.clients.gcloud_client"):
            client.delete_runner_instance("runner-12345", delivery_id="gce-delete-delivery-001")

        delivery_logs = [r for r in caplog.records if "gce-delete-delivery-001" in r.message]
        assert len(delivery_logs) >= 2

    def test_create_runner_instance_error_logs_delivery_id(self, mock_env_vars, mock_session, caplog):
        mock_session.request.return_value = _mock_response(500, {"error": {"message": "API Error"}})
        template = TemplateRef(name="gcp-ubuntu-24-04-12345678901234", self_link="https://example/tpl")
        client = GCloudClient()

        with caplog.at_level(logging.ERROR, logger="app.clients.gcloud_client"):
            with pytest.raises(GCEApiError, match="API Error"):
                client.create_runner_instance(
                    "fake-jit-config", template, "gcp-runner-abc", delivery_id="gce-error-delivery-001"
                )

        assert any("gce-error-delivery-001" in r.message for r in caplog.records)

    def test_delete_runner_instance_error_logs_delivery_id(self, mock_env_vars, mock_session, caplog):
        mock_session.request.return_value = _mock_response(500, {"error": {"message": "Delete Error"}})
        client = GCloudClient()

        with caplog.at_level(logging.ERROR, logger="app.clients.gcloud_client"):
            with pytest.raises(GCEApiError, match="Delete Error"):
                client.delete_runner_instance("runner-12345", delivery_id="gce-delerr-delivery-001")

        assert any("gce-delerr-delivery-001" in r.message for r in caplog.records)


class TestComputeRetryAndRequestId:
    def test_get_session_mounts_retry_only_on_compute_host(self):
        """Compute retry adapter mounts strictly on compute.googleapis.com without affecting GCS/Firestore."""
        fake_creds = MagicMock()
        with patch("app.clients.gcloud_client.google.auth.default", return_value=(fake_creds, "p1")):
            session = GCloudClient._get_session()

        compute_adapter = session.get_adapter("https://compute.googleapis.com/compute/v1/projects/p1")
        gcs_adapter = session.get_adapter("https://storage.googleapis.com/storage/v1/b/bucket")
        fs_adapter = session.get_adapter("https://firestore.googleapis.com/v1/projects/p1")

        retry = compute_adapter.max_retries
        assert retry.total == 2
        assert retry.connect == 0
        assert retry.read == 0
        assert retry.status == 2
        assert retry.status_forcelist == (502, 503, 504)
        assert retry.allowed_methods == frozenset({"GET", "DELETE"})
        assert retry.raise_on_status is False
        assert retry.respect_retry_after_header is False
        assert compute_adapter is not gcs_adapter
        assert compute_adapter is not fs_adapter

    def test_create_runner_auto_generates_uuid_request_id_and_caps_timeout(self, mock_env_vars, mock_session):
        """requestId defaults to a valid UUIDv4 and active webhook deadline caps HTTP timeout."""
        import uuid
        from app.utils.deadline import capped_timeout, request_deadline

        assert capped_timeout(30) == 30
        with request_deadline(0.1):
            assert capped_timeout(30) == 0.5
        with request_deadline(-0.01):
            with pytest.raises(TimeoutError, match="deadline exceeded"):
                capped_timeout(30)

        mock_session.request.return_value = _mock_response(200, {"name": "op-auto-uuid", "status": "RUNNING"})
        template = TemplateRef(name="gcp-mid-20260101000000", self_link="https://example/tpl")
        client = GCloudClient()

        with request_deadline(2.5):
            client.create_runner_instance("jit", template, "gcp-runner-1")

        _, kwargs = mock_session.request.call_args
        assert uuid.UUID(kwargs["params"]["requestId"]).version == 4
        assert 0.5 <= kwargs["timeout"] <= 2.5

    def test_wait_for_operation_running_and_timeout_leave_operation_in_flight(self, mock_env_vars, mock_session):
        """/wait returning RUNNING or timing out after insert succeeded returns instance name with RUNNING status."""
        import requests

        template = TemplateRef(name="gcp-mid-20260101000001", self_link="https://example/tpl")
        client = GCloudClient()

        # Case 1: /wait returns HTTP 200 but operation is still RUNNING.
        mock_session.request.side_effect = [
            _mock_response(200, {"name": "op-still-running", "status": "PENDING"}),
            _mock_response(200, {"name": "op-still-running", "status": "RUNNING"}),
        ]
        name1 = client.create_runner_instance("jit", template, "gcp-runner-run1", wait_for_operation=True)
        assert name1 == "gcp-runner-run1"
        assert client.last_operation_name == "op-still-running"
        assert client.last_operation_status == "RUNNING"

        # Case 2: /wait raises client Timeout after insert succeeded.
        mock_session.request.side_effect = [
            _mock_response(200, {"name": "op-wait-timeout", "status": "PENDING"}),
            requests.ReadTimeout("wait timed out"),
        ]
        name2 = client.create_runner_instance("jit", template, "gcp-runner-run2", wait_for_operation=True)
        assert name2 == "gcp-runner-run2"
        assert client.last_operation_name == "op-wait-timeout"
        assert client.last_operation_status == "RUNNING"

        # Case 3: /wait returns transient HTTP 503 GCEApiError after insert succeeded.
        mock_session.request.side_effect = [
            _mock_response(200, {"name": "op-wait-503", "status": "PENDING"}),
            _mock_response(503, {"error": {"message": "backend error"}}),
        ]
        name3 = client.create_runner_instance("jit", template, "gcp-runner-run3", wait_for_operation=True)
        assert name3 == "gcp-runner-run3"
        assert client.last_operation_name == "op-wait-503"
        assert client.last_operation_status == "RUNNING"

        # Case 4: /wait returns DONE with no error.
        mock_session.request.side_effect = [
            _mock_response(200, {"name": "op-wait-done", "status": "PENDING"}),
            _mock_response(200, {"name": "op-wait-done", "status": "DONE"}),
        ]
        name4 = client.create_runner_instance("jit", template, "gcp-runner-run4", wait_for_operation=True)
        assert name4 == "gcp-runner-run4"
        assert client.last_operation_name == "op-wait-done"
        assert client.last_operation_status == "DONE"

    def test_list_runner_status_snapshot_normalizes_dotted_labels_and_returns_names(self, mock_env_vars, mock_session):
        """list_runner_status_snapshot normalizes gha-runner labels and returns visible instance names."""
        mock_session.request.return_value = _mock_response(
            200,
            {
                "items": [
                    {
                        "name": "gcp-runner-p1-1",
                        "status": "PROVISIONING",
                        "labels": {"gha-runner": "gcp-ubuntu-24.04"},
                    },
                    {
                        "name": "gcp-runner-p1-2",
                        "status": "RUNNING",
                        "labels": {"gha-runner": "gcp-ubuntu-24-04"},
                    },
                ]
            },
        )
        client = GCloudClient()
        snap = client.list_runner_status_snapshot()
        assert snap["booting"]["gcp-ubuntu-24-04"] == 1
        assert snap["running"]["gcp-ubuntu-24-04"] == 1
        assert snap["names"] == {"gcp-runner-p1-1", "gcp-runner-p1-2"}
        assert mock_session.request.call_count == 1
