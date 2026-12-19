import pytest
import logging
from unittest.mock import Mock, patch
from app.services.webhook_service import WebhookService


class TestWebhookService:
    @patch('app.services.webhook_service.GCloudClient')
    @patch('app.services.webhook_service.GitHubClient')
    def test_handle_queued_job_with_matching_label(self, mock_gh_client_class, mock_gc_client_class):
        """Test handling queued job with matching label."""
        mock_gh_client = Mock()
        mock_gh_client.generate_jit_config.return_value = ("fake-jit", 7)
        mock_gh_client_class.return_value = mock_gh_client

        mock_gc_client = Mock()
        mock_gc_client.create_runner_instance.return_value = "gcp-runner-abc123"
        mock_gc_client_class.return_value = mock_gc_client

        service = WebhookService()

        payload = {
            'action': 'queued',
            'workflow_job': {
                'labels': ['gcp-ubuntu-24.04', 'linux']
            },
            'repository': {
                'html_url': 'https://github.com/owner/repo',
                'full_name': 'owner/repo'
            }
        }

        result = service.handle_workflow_job(payload, delivery_id="delivery-001")

        assert result == {"action": "created", "runner_name": "gcp-runner-abc123"}
        mock_gc_client.find_template.assert_called_once_with('gcp-ubuntu-24.04')
        instance_name = mock_gc_client.new_instance_name.return_value
        mock_gh_client.generate_jit_config.assert_called_once_with(
            instance_name, ['gcp-ubuntu-24.04'], delivery_id="delivery-001", repo_name='owner/repo'
        )
        mock_gc_client.create_runner_instance.assert_called_once_with(
            'fake-jit',
            mock_gc_client.find_template.return_value,
            instance_name,
            'owner/repo',
            delivery_id="delivery-001",
            runner_label='gcp-ubuntu-24.04',
        )

    @patch('app.services.webhook_service.GCloudClient')
    @patch('app.services.webhook_service.GitHubClient')
    def test_handle_queued_job_for_org(self, mock_gh_client_class, mock_gc_client_class):
        """Test handling queued job for organization."""
        mock_gh_client = Mock()
        mock_gh_client.generate_jit_config.return_value = ("fake-jit", 7)
        mock_gh_client_class.return_value = mock_gh_client

        mock_gc_client = Mock()
        mock_gc_client.create_runner_instance.return_value = "gcp-runner-org456"
        mock_gc_client_class.return_value = mock_gc_client

        service = WebhookService()

        payload = {
            'action': 'queued',
            'workflow_job': {
                'labels': ['gcp-ubuntu-24.04']
            },
            'organization': {
                'login': 'my-org'
            },
            'repository': {
                'html_url': 'https://github.com/my-org/repo',
                'full_name': 'my-org/repo'
            }
        }

        result = service.handle_workflow_job(payload, delivery_id="delivery-org-001")

        assert result == {"action": "created", "runner_name": "gcp-runner-org456"}
        mock_gh_client.generate_jit_config.assert_called_once_with(
            mock_gc_client.new_instance_name.return_value,
            ['gcp-ubuntu-24.04'],
            delivery_id="delivery-org-001",
            org_name='my-org',
        )

    @patch('app.services.webhook_service.GCloudClient')
    @patch('app.services.webhook_service.GitHubClient')
    def test_handle_queued_job_without_matching_label(self, mock_gh_client_class, mock_gc_client_class):
        """Test handling queued job without matching label."""
        mock_gh_client = Mock()
        mock_gh_client_class.return_value = mock_gh_client

        mock_gc_client = Mock()
        mock_gc_client_class.return_value = mock_gc_client

        service = WebhookService()

        payload = {
            'action': 'queued',
            'workflow_job': {
                'labels': ['ubuntu-latest']
            },
            'repository': {
                'html_url': 'https://github.com/owner/repo',
                'full_name': 'owner/repo'
            }
        }

        result = service.handle_workflow_job(
            payload, delivery_id="delivery-nomatch-001"
        )

        assert result == {"action": "ignored", "runner_name": None}
        mock_gh_client.generate_jit_config.assert_not_called()
        mock_gc_client.create_runner_instance.assert_not_called()

    @patch('app.services.webhook_service.GCloudClient')
    @patch('app.services.webhook_service.GitHubClient')
    def test_handle_completed_job(self, mock_gh_client_class, mock_gc_client_class):
        """Test handling completed job."""
        mock_gh_client = Mock()
        mock_gh_client_class.return_value = mock_gh_client

        mock_gc_client = Mock()
        mock_gc_client_class.return_value = mock_gc_client

        service = WebhookService()

        payload = {
            'action': 'completed',
            'workflow_job': {
                'runner_name': 'gcp-runner-12345'
            }
        }

        result = service.handle_workflow_job(
            payload, delivery_id="delivery-completed-001"
        )

        assert result == {"action": "deleted", "runner_name": "gcp-runner-12345"}
        mock_gc_client.delete_runner_instance.assert_called_once_with(
            'gcp-runner-12345', delivery_id="delivery-completed-001"
        )

    @patch('app.services.webhook_service.GCloudClient')
    @patch('app.services.webhook_service.GitHubClient')
    def test_handle_completed_job_no_runner_name(self, mock_gh_client_class, mock_gc_client_class):
        """Test handling completed job without runner name."""
        mock_gh_client = Mock()
        mock_gh_client_class.return_value = mock_gh_client

        mock_gc_client = Mock()
        mock_gc_client_class.return_value = mock_gc_client

        service = WebhookService()

        payload = {
            'action': 'completed',
            'workflow_job': {}
        }

        result = service.handle_workflow_job(
            payload, delivery_id="delivery-norunner-001"
        )

        assert result == {"action": "deleted", "runner_name": None}
        mock_gc_client.delete_runner_instance.assert_not_called()

    @patch('app.services.webhook_service.GCloudClient')
    @patch('app.services.webhook_service.GitHubClient')
    def test_handle_queued_job_raises_exception(self, mock_gh_client_class, mock_gc_client_class):
        """Test error handling when spawning runner fails."""
        mock_gh_client = Mock()
        mock_gh_client.generate_jit_config.side_effect = Exception("API Error")
        mock_gh_client_class.return_value = mock_gh_client

        mock_gc_client = Mock()
        mock_gc_client_class.return_value = mock_gc_client

        service = WebhookService()

        payload = {
            'action': 'queued',
            'workflow_job': {
                'labels': ['gcp-ubuntu-24.04']
            },
            'repository': {
                'html_url': 'https://github.com/owner/repo',
                'full_name': 'owner/repo'
            }
        }

        with pytest.raises(Exception, match="API Error"):
            service.handle_workflow_job(payload, delivery_id="delivery-error-001")

    @patch('app.services.webhook_service.GCloudClient')
    @patch('app.services.webhook_service.GitHubClient')
    def test_handle_queued_job_no_repo_or_org(self, mock_gh_client_class, mock_gc_client_class):
        """Test handling queued job when neither repo nor org is found."""
        mock_gh_client = Mock()
        mock_gh_client_class.return_value = mock_gh_client

        mock_gc_client = Mock()
        mock_gc_client_class.return_value = mock_gc_client

        service = WebhookService()

        payload = {
            'action': 'queued',
            'workflow_job': {
                'labels': ['gcp-ubuntu-24.04']
            }
        }

        result = service.handle_workflow_job(payload, delivery_id="delivery-norepo-001")

        assert result == {"action": "created", "runner_name": None}
        mock_gh_client.generate_jit_config.assert_not_called()
        mock_gc_client.create_runner_instance.assert_not_called()

    @patch('app.services.webhook_service.GCloudClient')
    @patch('app.services.webhook_service.GitHubClient')
    def test_handle_queued_job_no_template(self, mock_gh_client_class, mock_gc_client_class):
        """No matching template: no runner is registered with GitHub."""
        mock_gh_client = Mock()
        mock_gh_client_class.return_value = mock_gh_client
        mock_gc_client = Mock()
        mock_gc_client.find_template.return_value = None
        mock_gc_client_class.return_value = mock_gc_client

        service = WebhookService()
        payload = {
            'action': 'queued',
            'workflow_job': {'labels': ['gcp-unknown']},
            'repository': {'html_url': 'https://github.com/owner/repo', 'full_name': 'owner/repo'}
        }

        result = service.handle_workflow_job(payload, delivery_id="delivery-notemplate-001")

        assert result == {"action": "created", "runner_name": None}
        mock_gh_client.generate_jit_config.assert_not_called()
        mock_gc_client.create_runner_instance.assert_not_called()

    @patch('app.services.webhook_service.GCloudClient')
    @patch('app.services.webhook_service.GitHubClient')
    def test_handle_queued_job_vm_failure_deletes_runner(self, mock_gh_client_class, mock_gc_client_class):
        """If the VM can't be created, the JIT runner registration is removed."""
        mock_gh_client = Mock()
        mock_gh_client.generate_jit_config.return_value = ("fake-jit", 7)
        mock_gh_client_class.return_value = mock_gh_client
        mock_gc_client = Mock()
        mock_gc_client.create_runner_instance.side_effect = Exception("GCE Error")
        mock_gc_client_class.return_value = mock_gc_client

        service = WebhookService()
        payload = {
            'action': 'queued',
            'workflow_job': {'labels': ['gcp-ubuntu-24.04']},
            'organization': {'login': 'my-org'},
            'repository': {'html_url': 'https://github.com/my-org/repo', 'full_name': 'my-org/repo'}
        }

        with pytest.raises(Exception, match="GCE Error"):
            service.handle_workflow_job(payload, delivery_id="delivery-vmfail-001")

        mock_gh_client.delete_runner.assert_called_once_with(
            7, delivery_id="delivery-vmfail-001", org_name='my-org'
        )

    @patch('app.services.webhook_service.GCloudClient')
    @patch('app.services.webhook_service.GitHubClient')
    def test_handle_completed_job_with_error(self, mock_gh_client_class, mock_gc_client_class):
        """Test error handling when deleting runner fails."""
        mock_gh_client = Mock()
        mock_gh_client_class.return_value = mock_gh_client

        mock_gc_client = Mock()
        mock_gc_client.delete_runner_instance.side_effect = Exception("Delete Error")
        mock_gc_client_class.return_value = mock_gc_client

        service = WebhookService()

        payload = {
            'action': 'completed',
            'workflow_job': {
                'runner_name': 'gcp-runner-12345'
            }
        }

        # Should not raise exception, just log error and return runner_name
        result = service.handle_workflow_job(payload, delivery_id="delivery-delerr-001")

        assert result == {"action": "deleted", "runner_name": "gcp-runner-12345"}
        mock_gc_client.delete_runner_instance.assert_called_once_with(
            'gcp-runner-12345', delivery_id="delivery-delerr-001"
        )


class TestWebhookServiceDeliveryIdLogging:
    """Tests to verify that delivery_id is logged throughout the webhook service."""

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_delivery_id_logged_on_queued_job(
        self, mock_gh_client_class, mock_gc_client_class, caplog
    ):
        """Test that delivery_id appears in logs when processing a queued job."""
        mock_gh_client = Mock()
        mock_gh_client.generate_jit_config.return_value = ("fake-jit", 7)
        mock_gh_client_class.return_value = mock_gh_client

        mock_gc_client = Mock()
        mock_gc_client.create_runner_instance.return_value = "runner-abc123"
        mock_gc_client_class.return_value = mock_gc_client

        service = WebhookService()

        payload = {
            "action": "queued",
            "workflow_job": {"labels": ["gcp-ubuntu-24.04"]},
            "repository": {
                "html_url": "https://github.com/owner/repo",
                "full_name": "owner/repo",
            },
        }

        with caplog.at_level(logging.INFO, logger="app.services.webhook_service"):
            service.handle_workflow_job(payload, delivery_id="queued-delivery-123")

        delivery_logs = [
            r for r in caplog.records if "queued-delivery-123" in r.message
        ]
        assert (
            len(delivery_logs) >= 2
        ), "Expected delivery_id in at least 2 log lines (processing + label match)"

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_delivery_id_logged_on_completed_job(
        self, mock_gh_client_class, mock_gc_client_class, caplog
    ):
        """Test that delivery_id appears in logs when processing a completed job."""
        mock_gh_client = Mock()
        mock_gh_client_class.return_value = mock_gh_client

        mock_gc_client = Mock()
        mock_gc_client_class.return_value = mock_gc_client

        service = WebhookService()

        payload = {
            "action": "completed",
            "workflow_job": {"runner_name": "runner-12345"},
        }

        with caplog.at_level(logging.INFO, logger="app.services.webhook_service"):
            service.handle_workflow_job(payload, delivery_id="completed-delivery-456")

        delivery_logs = [
            r for r in caplog.records if "completed-delivery-456" in r.message
        ]
        assert (
            len(delivery_logs) >= 2
        ), "Expected delivery_id in at least 2 log lines (processing + cleanup)"

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_delivery_id_logged_on_no_matching_label(
        self, mock_gh_client_class, mock_gc_client_class, caplog
    ):
        """Test that delivery_id appears in warning log when no matching label."""
        mock_gh_client_class.return_value = Mock()
        mock_gc_client_class.return_value = Mock()

        service = WebhookService()

        payload = {
            "action": "queued",
            "workflow_job": {"labels": ["ubuntu-latest"]},
            "repository": {
                "html_url": "https://github.com/owner/repo",
                "full_name": "owner/repo",
            },
        }

        with caplog.at_level(logging.WARNING, logger="app.services.webhook_service"):
            service.handle_workflow_job(payload, delivery_id="nomatch-delivery-789")

        assert any(
            "nomatch-delivery-789" in r.message for r in caplog.records
        ), "delivery_id not found in warning log for non-matching labels"

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_delivery_id_logged_on_spawn_error(
        self, mock_gh_client_class, mock_gc_client_class, caplog
    ):
        """Test that delivery_id appears in error log when spawning fails."""
        mock_gh_client = Mock()
        mock_gh_client.generate_jit_config.side_effect = Exception("API Error")
        mock_gh_client_class.return_value = mock_gh_client

        mock_gc_client_class.return_value = Mock()

        service = WebhookService()

        payload = {
            "action": "queued",
            "workflow_job": {"labels": ["gcp-ubuntu-24.04"]},
            "repository": {
                "html_url": "https://github.com/owner/repo",
                "full_name": "owner/repo",
            },
        }

        with caplog.at_level(logging.ERROR, logger="app.services.webhook_service"):
            with pytest.raises(Exception, match="API Error"):
                service.handle_workflow_job(payload, delivery_id="error-delivery-999")

        assert any(
            "error-delivery-999" in r.message for r in caplog.records
        ), "delivery_id not found in error log on spawn failure"

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_delivery_id_forwarded_to_gcloud_client(
        self, mock_gh_client_class, mock_gc_client_class
    ):
        """Test that delivery_id is forwarded to gcloud client on create and delete."""
        mock_gh_client = Mock()
        mock_gh_client.generate_jit_config.return_value = ("fake-jit", 7)
        mock_gh_client_class.return_value = mock_gh_client

        mock_gc_client = Mock()
        mock_gc_client.create_runner_instance.return_value = "runner-fwd-123"
        mock_gc_client_class.return_value = mock_gc_client

        service = WebhookService()

        # Test create path
        payload = {
            "action": "queued",
            "workflow_job": {"labels": ["gcp-ubuntu-24.04"]},
            "repository": {
                "html_url": "https://github.com/owner/repo",
                "full_name": "owner/repo",
            },
        }
        service.handle_workflow_job(payload, delivery_id="fwd-create-001")
        mock_gc_client.create_runner_instance.assert_called_once_with(
            "fake-jit",
            mock_gc_client.find_template.return_value,
            mock_gc_client.new_instance_name.return_value,
            "owner/repo",
            delivery_id="fwd-create-001",
            runner_label="gcp-ubuntu-24.04",
        )

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_delivery_id_forwarded_to_github_client(
        self, mock_gh_client_class, mock_gc_client_class
    ):
        """Test that delivery_id is forwarded to github client on token request."""
        mock_gh_client = Mock()
        mock_gh_client.generate_jit_config.return_value = ("fake-jit", 7)
        mock_gh_client_class.return_value = mock_gh_client

        mock_gc_client = Mock()
        mock_gc_client.create_runner_instance.return_value = "runner-fwd-456"
        mock_gc_client_class.return_value = mock_gc_client

        service = WebhookService()

        payload = {
            "action": "queued",
            "workflow_job": {"labels": ["gcp-ubuntu-24.04"]},
            "repository": {
                "html_url": "https://github.com/owner/repo",
                "full_name": "owner/repo",
            },
        }
        service.handle_workflow_job(payload, delivery_id="fwd-gh-001")
        mock_gh_client.generate_jit_config.assert_called_once_with(
            mock_gc_client.new_instance_name.return_value,
            ["gcp-ubuntu-24.04"],
            delivery_id="fwd-gh-001",
            repo_name="owner/repo",
        )


class TestReconcileQueuedJobs:
    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_reconcile_creates_only_the_deficit_and_skips_fresh_jobs(
        self, mock_gh_client_class, mock_gc_client_class
    ):
        """Only queued jobs older than 30s count, and only the missing runners are created."""
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc).isoformat()
        mock_gh_client = Mock()
        mock_gh_client.list_queued_gcp_jobs.return_value = [
            {"repo": "owner/repo", "org": None, "job_id": 101,
             "labels": ["gcp-std"], "created_at": "2020-01-01T00:00:00Z"},
            {"repo": "owner/repo", "org": None, "job_id": 102,
             "labels": ["gcp-std"], "created_at": "2020-01-01T00:00:00Z"},
            {"repo": "owner/repo", "org": None, "job_id": 103,
             "labels": ["gcp-std"], "created_at": now},
        ]
        mock_gh_client_class.return_value = mock_gh_client

        mock_gc_client = Mock()
        mock_gc_client.list_runner_template_counts.return_value = {"gcp-std": 1}
        mock_gc_client_class.return_value = mock_gc_client

        service = WebhookService()
        service._handle_queued_job = Mock(return_value="gcp-runner-new")

        created = service.reconcile_queued_jobs()

        assert created == ["gcp-runner-new"]
        service._handle_queued_job.assert_called_once_with(
            "gcp-std", "owner/repo", None, delivery_id="reconcile", wait_for_operation=True
        )

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_reconcile_does_not_starve_when_running_vms_match_in_progress_jobs(
        self, mock_gh_client_class, mock_gc_client_class
    ):
        """RUNNING VMs executing in_progress jobs do not cancel out queued jobs."""
        from collections import Counter

        mock_gh_client = Mock()
        mock_gh_client.list_runner_jobs_snapshot.return_value = {
            "queued": [
                {"repo": "owner/repo", "org": None, "job_id": 201, "labels": ["gcp-std"],
                 "template": "gcp-std", "created_at": "2020-01-01T00:00:00Z"},
                {"repo": "owner/repo", "org": None, "job_id": 202, "labels": ["dependabot"],
                 "template": "dependabot", "created_at": "2020-01-01T00:00:00Z"},
            ],
            "in_progress_counts": Counter({"gcp-std": 2}),
        }
        mock_gh_client_class.return_value = mock_gh_client

        mock_gc_client = Mock()
        mock_gc_client.list_runner_status_counts.return_value = (Counter(), Counter({"gcp-std": 2}))
        mock_gc_client_class.return_value = mock_gc_client

        service = WebhookService()
        service._handle_queued_job = Mock(side_effect=["gcp-runner-1", "gcp-runner-dependabot-2"])

        created = service.reconcile_queued_jobs()

        assert created == ["gcp-runner-1", "gcp-runner-dependabot-2"]
        assert service._handle_queued_job.call_count == 2

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_reconcile_skips_when_booting_vm_already_covers_queued_job(
        self, mock_gh_client_class, mock_gc_client_class
    ):
        """PROVISIONING/STAGING VMs count as unmatched capacity so reconcile does not double-spawn."""
        from collections import Counter

        mock_gh_client = Mock()
        mock_gh_client.list_runner_jobs_snapshot.return_value = {
            "queued": [
                {"repo": "owner/repo", "org": None, "job_id": 301, "labels": ["gcp-mid"],
                 "template": "gcp-mid", "created_at": "2020-01-01T00:00:00Z"},
            ],
            "in_progress_counts": Counter({"gcp-mid": 1}),
        }
        mock_gh_client_class.return_value = mock_gh_client

        mock_gc_client = Mock()
        mock_gc_client.list_runner_status_counts.return_value = (
            Counter({"gcp-mid": 1}),
            Counter({"gcp-mid": 1}),
        )
        mock_gc_client_class.return_value = mock_gc_client

        service = WebhookService()
        service._handle_queued_job = Mock()

        assert service.reconcile_queued_jobs() == []
        service._handle_queued_job.assert_not_called()


class TestMultiPoolWebhookLifecycle:
    """Tests for fast-path multi-pool failover, stateless completed delete, and inflight op tracking."""

    def _setup_two_pools(self, tmp_path):
        from app.services.pool_service import PoolStore

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "analytics_firestore_enabled": False,
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-proj-1",
                        "zones": ["asia-east2-a"],
                        "weight": 100,
                        "enabled": True,
                    },
                    {
                        "key": "p2",
                        "project_id": "example-proj-2",
                        "zones": ["asia-east2-b"],
                        "weight": 0,
                        "enabled": True,
                    },
                ],
            }
        )
        return store

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_sync_quota_error_fails_over_to_standby_pool_and_records_inflight_op(
        self, mock_gh_class, mock_gc_class, tmp_path
    ):
        from app.clients.gcloud_client import GCEApiError, TemplateRef

        store = self._setup_two_pools(tmp_path)
        mock_gh = Mock()
        mock_gh.generate_jit_config.side_effect = [("jit-1", 11), ("jit-2", 22)]
        mock_gh_class.return_value = mock_gh

        mock_gc = Mock()
        mock_gc.find_template.return_value = TemplateRef("gcp-mid-20260101000001", "https://example/tpl")
        mock_gc.new_instance_name.side_effect = [
            "gcp-runner-p1-1111111111111111",
            "gcp-runner-p2-2222222222222222",
        ]

        def _create(*args, **kwargs):
            if kwargs.get("project_id") == "example-proj-1":
                raise GCEApiError(403, "QUOTA_EXCEEDED", "Quota CPUS_ALL_REGIONS exceeded")
            mock_gc.last_operation_name = "op-p2-ok"
            return "gcp-runner-p2-2222222222222222"

        mock_gc.create_runner_instance.side_effect = _create
        mock_gc_class.return_value = mock_gc

        service = WebhookService(pool_store=store)
        payload = {
            "action": "queued",
            "workflow_job": {"id": 901, "labels": ["gcp-mid"]},
            "repository": {"html_url": "https://github.com/org/repo", "full_name": "org/repo"},
        }
        result = service.handle_workflow_job(payload, delivery_id="failover-1")

        assert result == {"action": "created", "runner_name": "gcp-runner-p2-2222222222222222"}
        # Failed attempt on p1 cleaned up its JIT runner registration.
        mock_gh.delete_runner.assert_called_once_with(11, delivery_id="failover-1", repo_name="org/repo")
        # Pending store recorded inflight op WITHOUT storing plaintext JIT config.
        pending, _ = store.load_pending()
        assert len(pending["inflight_ops"]) == 1
        assert pending["inflight_ops"][0]["op_name"] == "op-p2-ok"
        assert "jit" not in str(pending["inflight_ops"][0]).lower()

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_completed_deletes_exact_pool_including_archived(self, mock_gh_class, mock_gc_class, tmp_path):
        store = self._setup_two_pools(tmp_path)
        store.remove_or_archive_pool("p2", active_vm_count=1)

        mock_gc = Mock()
        mock_gc.delete_runner_instance.return_value = True
        mock_gc_class.return_value = mock_gc
        mock_gh_class.return_value = Mock()

        service = WebhookService(pool_store=store)
        payload = {
            "action": "completed",
            "workflow_job": {"runner_name": "gcp-runner-p2-2222222222222222"},
        }
        result = service.handle_workflow_job(payload, delivery_id="done-p2")

        assert result == {"action": "deleted", "runner_name": "gcp-runner-p2-2222222222222222"}
        mock_gc.delete_runner_instance.assert_called_once_with(
            "gcp-runner-p2-2222222222222222",
            delivery_id="done-p2",
            project_id="example-proj-2",
            zone="asia-east2-b",
            ignore_not_found=True,
        )

    @patch("app.services.webhook_service.build_github_client")
    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_reconcile_waits_on_running_op_and_retries_only_on_done_error(
        self, mock_gh_class, mock_gc_class, mock_build_gh, tmp_path
    ):
        import time
        from app.clients.gcloud_client import GCEApiError

        store = self._setup_two_pools(tmp_path)
        now = time.time()
        store.save_pending(
            {
                "inflight_ops": [
                    {
                        "op_name": "op-still-running",
                        "pool_key": "p1",
                        "project_id": "example-proj-1",
                        "zone": "asia-east2-a",
                        "instance_name": "gcp-runner-p1-aaaaaaaaaaaaaaaa",
                        "runner_id": 51,
                        "template_name": "gcp-mid",
                        "repo": "org/repo",
                        "org": None,
                        "app_key": "default",
                        "job_id": 701,
                        "created_at": now,
                    },
                    {
                        "op_name": "op-async-failed",
                        "pool_key": "p1",
                        "project_id": "example-proj-1",
                        "zone": "asia-east2-a",
                        "instance_name": "gcp-runner-p1-bbbbbbbbbbbbbbbb",
                        "runner_id": 52,
                        "template_name": "gcp-mid",
                        "repo": "org/repo",
                        "org": None,
                        "app_key": "default",
                        "job_id": 702,
                        "created_at": now,
                    },
                ],
                "queued_retries": [],
                "last_delivery_check_ts": now,
                "last_full_sweep_ts": now,
            }
        )

        mock_gh = Mock()
        mock_gh.get_job_status.return_value = "queued"
        mock_build_gh.return_value = mock_gh
        mock_gh_class.return_value = mock_gh

        mock_gc = Mock()
        mock_gc.get_zone_operation.side_effect = [
            {"name": "op-still-running", "status": "RUNNING", "error": None, "errors": []},
            {
                "name": "op-async-failed",
                "status": "DONE",
                "error": GCEApiError(403, "ZONE_RESOURCE_POOL_EXHAUSTED", "stockout"),
                "errors": [{"code": "ZONE_RESOURCE_POOL_EXHAUSTED"}],
            },
        ]
        mock_gc_class.return_value = mock_gc

        service = WebhookService(pool_store=store)
        service._handle_queued_job = Mock(return_value="gcp-runner-p2-cccccccccccccccc")

        created = service.reconcile_queued_jobs()

        # op-still-running stayed in pending without deleting runner 51 or double-spawning!
        # op-async-failed deleted runner 52 and retried job 702.
        assert created == ["gcp-runner-p2-cccccccccccccccc"]
        mock_gh.delete_runner.assert_called_once_with(52, delivery_id="reconcile-op", repo_name="org/repo")
        pending_after, _ = store.load_pending()
        assert [op["op_name"] for op in pending_after["inflight_ops"]] == ["op-still-running"]
        assert pending_after["queued_retries"] == []

    @patch("app.services.webhook_service.build_github_client")
    @patch("app.services.webhook_service.GCloudClient")
    def test_reconcile_skips_unfinished_app_isolates_sweep_error_and_drops_unknown_app_key(
        self, mock_gc_class, mock_build_gh, monkeypatch, tmp_path
    ):
        import json
        import time

        store = self._setup_two_pools(tmp_path)
        monkeypatch.setenv(
            "GITHUB_APPS_JSON",
            json.dumps(
                [
                    {
                        "key": "broken",
                        "app_id": "1001",
                        "installation_id": "5001",
                        "private_key": "P1",
                        "webhook_secret": "W1",
                    },
                    {
                        "key": "healthy",
                        "app_id": "1002",
                        "installation_id": "5002",
                        "private_key": "P2",
                        "webhook_secret": "W2",
                    },
                    {
                        "key": "unfinished",
                        "app_id": "1003",
                        "installation_id": "",
                        "private_key": "P3",
                        "webhook_secret": "W3",
                    },
                ]
            ),
        )
        now = time.time()
        store.save_pending(
            {
                "inflight_ops": [],
                "queued_retries": [
                    {
                        "template_name": "gcp-mid",
                        "repo": "deleted-org/repo",
                        "org": None,
                        "app_key": "deleted-app",
                        "job_id": 999,
                        "created_at": now,
                    }
                ],
                "last_delivery_check_ts": now,
                "last_full_sweep_ts": 0,
            }
        )

        broken_gh = Mock()
        broken_gh.list_runner_jobs_snapshot.side_effect = RuntimeError("GitHub 403 revoked")
        healthy_gh = Mock()
        healthy_gh.list_runner_jobs_snapshot.return_value = {
            "queued": [
                {
                    "job_id": 888,
                    "repo": "good-org/repo",
                    "org": None,
                    "labels": ["gcp-mid"],
                    "template": "gcp-mid",
                    "created_at": "2020-01-01T00:00:00Z",
                }
            ],
            "in_progress_counts": {},
        }

        def _build(cfg):
            assert cfg.key != "unfinished"  # Unfinished app must never be built/reconciled.
            return broken_gh if cfg.key == "broken" else healthy_gh

        mock_build_gh.side_effect = _build
        mock_gc_class.return_value.list_runner_status_counts.return_value = ({}, {})

        service = WebhookService(pool_store=store)
        service._handle_queued_job = Mock(return_value="gcp-runner-p1-1111222233334444")

        created = service.reconcile_queued_jobs(force_sweep=True)

        # Healthy app succeeded despite broken app raising, and deleted-app retry was dropped (not sent to default).
        assert created == ["gcp-runner-p1-1111222233334444"]
        assert service._handle_queued_job.call_count == 1
        assert service._handle_queued_job.call_args.kwargs["app_key"] == "healthy"
        pending_after, _ = store.load_pending()
        assert pending_after["queued_retries"] == []

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_completed_job_emits_template_repo_and_app_key(
        self, _mock_gh_class, mock_gc_class, tmp_path
    ):
        from app.services.pool_service import PoolStore

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "analytics_firestore_enabled": True,
                "pools": [
                    {
                        "key": "p2",
                        "project_id": "example-p2",
                        "zones": ["asia-east2-a"],
                        "weight": 50,
                        "enabled": True,
                    }
                ],
            }
        )
        mock_gc_class.return_value.delete_runner_instance.return_value = True

        service = WebhookService(pool_store=store)
        service.app_key = "org"
        emitted = []
        service._emit_analytics = lambda **ev: emitted.append(ev)

        payload = {
            "action": "completed",
            "workflow_job": {
                "runner_name": "gcp-runner-p2-1122334455667788",
                "labels": ["self-hosted", "gcp-std"],
            },
            "repository": {"full_name": "example-org/example-repo"},
        }
        res = service.handle_workflow_job(payload, delivery_id="deliv-done")

        assert res == {"action": "deleted", "runner_name": "gcp-runner-p2-1122334455667788"}
        assert len(emitted) == 1
        assert emitted[0]["outcome"] == "completed"
        assert emitted[0]["template"] == "gcp-std"
        assert emitted[0]["repo"] == "example-org/example-repo"
        assert emitted[0]["app_key"] == "org"
        assert emitted[0]["pool_key"] == "p2"
