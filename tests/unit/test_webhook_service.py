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

        # Delete failures propagate so GitHub marks the webhook failed and redelivery can recover.
        with pytest.raises(Exception, match="Delete Error"):
            service.handle_workflow_job(payload, delivery_id="delivery-delerr-001")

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

    def _setup_two_pools(self, tmp_path, analytics_enabled=False):
        from app.services.pool_service import PoolStore

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "analytics_firestore_enabled": analytics_enabled,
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
        emitted = []
        service._emit_analytics = lambda **ev: emitted.append(ev)
        payload = {
            "action": "queued",
            "workflow_job": {
                "id": 901,
                "run_id": 902,
                "html_url": "https://github.com/org/repo/actions/runs/902/job/901",
                "labels": ["gcp-mid"],
            },
            "repository": {"html_url": "https://github.com/org/repo", "full_name": "org/repo"},
        }
        result = service.handle_workflow_job(payload, delivery_id="failover-1")

        assert result == {"action": "created", "runner_name": "gcp-runner-p2-2222222222222222"}
        assert len(emitted) == 2
        assert emitted[0]["outcome"] == "created"
        assert emitted[1]["outcome"] == "failover"
        assert emitted[0]["runner_name"] == "gcp-runner-p2-2222222222222222"
        assert emitted[1]["runner_name"] == "gcp-runner-p1-1111111111111111"
        assert emitted[0]["job_id"] == 901
        assert emitted[0]["run_id"] == 902
        assert emitted[0]["job_url"] == "https://github.com/org/repo/actions/runs/902/job/901"
        assert emitted[1]["job_id"] == 901
        assert emitted[1]["run_id"] == 902
        assert emitted[1]["job_url"] == "https://github.com/org/repo/actions/runs/902/job/901"
        # Failed attempt on p1 cleaned up its JIT runner registration.
        mock_gh.delete_runner.assert_called_once_with(11, delivery_id="failover-1", repo_name="org/repo")
        # Pending store recorded inflight op WITHOUT storing plaintext JIT config.
        pending, _ = store.load_pending()
        assert len(pending["inflight_ops"]) == 1
        assert pending["inflight_ops"][0]["op_name"] == "op-p2-ok"
        assert pending["inflight_ops"][0]["run_id"] == 902
        assert pending["inflight_ops"][0]["job_url"] == "https://github.com/org/repo/actions/runs/902/job/901"
        assert "jit" not in str(pending["inflight_ops"][0]).lower()

    @patch("app.services.webhook_service.AnalyticsService")
    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_analytics_failure_does_not_delete_created_runner(
        self, mock_gh_class, mock_gc_class, mock_analytics_class, tmp_path
    ):
        from app.clients.gcloud_client import TemplateRef

        store = self._setup_two_pools(tmp_path, analytics_enabled=True)
        mock_gh = Mock()
        mock_gh.generate_jit_config.return_value = ("jit-1", 11)
        mock_gh_class.return_value = mock_gh
        mock_gc = Mock()
        mock_gc.find_template.return_value = TemplateRef("gcp-mid-20260101000001", "https://example/tpl")
        mock_gc.new_instance_name.return_value = "gcp-runner-p1-3333333333333333"
        mock_gc.create_runner_instance.return_value = "gcp-runner-p1-3333333333333333"
        mock_gc.last_operation_name = ""
        mock_gc_class.return_value = mock_gc
        mock_analytics_class.side_effect = RuntimeError("firestore down")

        service = WebhookService(pool_store=store)
        payload = {
            "action": "queued",
            "workflow_job": {"id": 911, "labels": ["gcp-mid"]},
            "repository": {"html_url": "https://github.com/org/repo", "full_name": "org/repo"},
        }
        result = service.handle_workflow_job(payload, delivery_id="analytics-down")

        assert result == {"action": "created", "runner_name": "gcp-runner-p1-3333333333333333"}
        mock_gh.delete_runner.assert_not_called()
        mock_gc.create_runner_instance.assert_called_once()

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_analytics_toggle_read_failure_is_non_fatal(self, _mock_gh_class, _mock_gc_class):
        store = Mock()
        store.is_persistent = True
        store.is_analytics_enabled.side_effect = RuntimeError("toggle read failed")
        service = WebhookService(pool_store=store)

        assert service._emit_analytics(pool_key="p1", outcome="created") is None

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_paused_pool_queued_retry_persists_job_identity(self, _mock_gh_class, _mock_gc_class, tmp_path):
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
                        "weight": 50,
                        "enabled": False,
                    }
                ],
            }
        )
        service = WebhookService(pool_store=store)
        payload = {
            "action": "queued",
            "workflow_job": {
                "id": 921,
                "run_id": 922,
                "html_url": "https://github.com/org/repo/actions/runs/922/job/921",
                "labels": ["gcp-mid"],
            },
            "repository": {"html_url": "https://github.com/org/repo", "full_name": "org/repo"},
        }

        result = service.handle_workflow_job(payload, delivery_id="paused-1")

        assert result == {"action": "queued", "runner_name": None}
        pending, _ = store.load_pending()
        retry = pending["queued_retries"][0]
        assert retry["job_id"] == 921
        assert retry["run_id"] == 922
        assert retry["job_url"] == "https://github.com/org/repo/actions/runs/922/job/921"

    @patch("app.services.webhook_service.AnalyticsService")
    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_failover_selected_before_deferred_analytics_emit(
        self, mock_gh_class, mock_gc_class, mock_analytics_class, tmp_path
    ):
        from app.clients.gcloud_client import GCEApiError, TemplateRef

        store = self._setup_two_pools(tmp_path, analytics_enabled=True)
        mock_gh = Mock()
        mock_gh.generate_jit_config.return_value = ("jit-1", 11)
        mock_gh_class.return_value = mock_gh
        mock_gc = Mock()
        mock_gc.find_template.return_value = TemplateRef("gcp-mid-20260101000001", "https://example/tpl")
        mock_gc.new_instance_name.side_effect = [
            "gcp-runner-p1-4444444444444444",
            "gcp-runner-p2-5555555555555555",
        ]
        mock_gc.create_runner_instance.side_effect = [
            GCEApiError(403, "QUOTA_EXCEEDED", "quota"),
            "gcp-runner-p2-5555555555555555",
        ]
        mock_gc.last_operation_name = ""
        mock_gc_class.return_value = mock_gc
        mock_analytics = Mock()
        emit_create_counts = []

        def _record_event(event, timeout=None):
            emit_create_counts.append((event["outcome"], mock_gc.create_runner_instance.call_count))

        mock_analytics.record_event.side_effect = _record_event
        mock_analytics_class.return_value = mock_analytics
        service = WebhookService(pool_store=store)
        payload = {
            "action": "queued",
            "workflow_job": {
                "id": 931,
                "run_id": 932,
                "html_url": "https://github.com/org/repo/actions/runs/932/job/931",
                "labels": ["gcp-mid"],
            },
            "repository": {"html_url": "https://github.com/org/repo", "full_name": "org/repo"},
        }

        result = service.handle_workflow_job(payload, delivery_id="deferred-1")

        assert result == {"action": "created", "runner_name": "gcp-runner-p2-5555555555555555"}
        assert emit_create_counts == [("created", 2), ("failover", 2)]
        assert 0 < mock_analytics.record_event.call_args_list[0].kwargs["timeout"] <= 1.5

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_deferred_failover_emitted_when_later_jit_request_raises(
        self, mock_gh_class, mock_gc_class, tmp_path
    ):
        from app.clients.gcloud_client import GCEApiError, TemplateRef

        store = self._setup_two_pools(tmp_path, analytics_enabled=True)
        mock_gh = Mock()
        mock_gh.generate_jit_config.side_effect = [("jit-1", 11), RuntimeError("jit down")]
        mock_gh_class.return_value = mock_gh
        mock_gc = Mock()
        mock_gc.find_template.return_value = TemplateRef("gcp-mid-20260101000001", "https://example/tpl")
        mock_gc.new_instance_name.side_effect = [
            "gcp-runner-p1-6666666666666666",
            "gcp-runner-p2-7777777777777777",
        ]
        mock_gc.create_runner_instance.side_effect = GCEApiError(403, "QUOTA_EXCEEDED", "quota")
        mock_gc.last_operation_name = ""
        mock_gc_class.return_value = mock_gc
        service = WebhookService(pool_store=store)
        emitted = []
        service._emit_analytics = lambda **ev: emitted.append(ev)
        payload = {
            "action": "queued",
            "workflow_job": {"id": 941, "run_id": 942, "labels": ["gcp-mid"]},
            "repository": {"html_url": "https://github.com/org/repo", "full_name": "org/repo"},
        }

        with pytest.raises(RuntimeError, match="jit down"):
            service.handle_workflow_job(payload, delivery_id="jit-error")

        assert len(emitted) == 1
        assert emitted[0]["outcome"] == "failover"
        assert emitted[0]["runner_name"] == "gcp-runner-p1-6666666666666666"
        assert emitted[0]["job_id"] == 941
        assert emitted[0]["run_id"] == 942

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
                        "run_id": 802,
                        "job_url": "https://github.com/org/repo/actions/runs/802/job/702",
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
        emitted = []
        service._emit_analytics = lambda **ev: emitted.append(ev)

        created = service.reconcile_queued_jobs()

        # op-still-running stayed in pending without deleting runner 51 or double-spawning!
        # op-async-failed deleted runner 52 and retried job 702.
        assert created == ["gcp-runner-p2-cccccccccccccccc"]
        assert len(emitted) == 1
        assert emitted[0]["outcome"] == "failover"
        assert emitted[0]["runner_name"] == "gcp-runner-p1-bbbbbbbbbbbbbbbb"
        assert emitted[0]["pool_key"] == "p1"
        assert emitted[0]["job_id"] == 702
        assert emitted[0]["run_id"] == 802
        assert emitted[0]["job_url"] == "https://github.com/org/repo/actions/runs/802/job/702"
        assert emitted[0]["reason"] == "ZONE_RESOURCE_POOL_EXHAUSTED"
        mock_gh.delete_runner.assert_called_once_with(52, delivery_id="reconcile-op", repo_name="org/repo")
        assert service._handle_queued_job.call_args.kwargs["run_id"] == 802
        assert (
            service._handle_queued_job.call_args.kwargs["job_url"]
            == "https://github.com/org/repo/actions/runs/802/job/702"
        )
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
                    "run_id": 889,
                    "job_url": "https://github.com/good-org/repo/actions/runs/889/job/888",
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
        assert service._handle_queued_job.call_args.kwargs["job_id"] == 888
        assert service._handle_queued_job.call_args.kwargs["run_id"] == 889
        assert (
            service._handle_queued_job.call_args.kwargs["job_url"]
            == "https://github.com/good-org/repo/actions/runs/889/job/888"
        )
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
                "id": 501,
                "run_id": 601,
                "html_url": "https://github.com/example-org/example-repo/actions/runs/601/job/501",
                "started_at": "2026-12-19T11:50:00Z",
                "completed_at": "2026-12-19T11:54:00Z",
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
        assert emitted[0]["job_id"] == 501
        assert emitted[0]["run_id"] == 601
        assert emitted[0]["job_url"] == (
            "https://github.com/example-org/example-repo/actions/runs/601/job/501"
        )
        assert emitted[0]["job_started_at"] == "2026-12-19T11:50:00Z"
        assert emitted[0]["job_completed_at"] == "2026-12-19T11:54:00Z"

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_completed_does_not_emit_when_a_zone_delete_errors(self, _mock_gh_class, mock_gc_class, tmp_path):
        from app.services.pool_service import PoolStore

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "analytics_firestore_enabled": True,
                "pools": [
                    {
                        "key": "p2",
                        "project_id": "example-p2",
                        "zones": ["asia-east2-a", "asia-east2-b"],
                        "weight": 50,
                        "enabled": True,
                    }
                ],
            }
        )
        mock_gc_class.return_value.delete_runner_instance.side_effect = [RuntimeError("GCE 503"), False]
        service = WebhookService(pool_store=store)
        emitted = []
        service._emit_analytics = lambda **ev: emitted.append(ev)
        payload = {
            "action": "completed",
            "workflow_job": {
                "runner_name": "gcp-runner-p2-1122334455667788",
                "labels": ["gcp-std"],
            },
            "repository": {"full_name": "example-org/example-repo"},
        }

        with pytest.raises(RuntimeError, match="GCE 503"):
            service.handle_workflow_job(payload, delivery_id="deliv-zone-error")

        assert emitted == []

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_completed_job_already_absent_emits_completed_with_sanitized_identity(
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
        mock_gc_class.return_value.delete_runner_instance.return_value = False
        service = WebhookService(pool_store=store)
        service.app_key = "org"
        emitted = []
        service._emit_analytics = lambda **ev: emitted.append(ev)
        payload = {
            "action": "completed",
            "workflow_job": {
                "runner_name": "gcp-runner-p2-1122334455667788",
                "id": 502,
                "run_id": 602,
                "html_url": "javascript:alert(1)",
                "labels": ["gcp-std"],
                "started_at": "2026-12-19T11:50:00Z",
                "completed_at": "2026-12-19T11:54:00Z",
            },
            "repository": {"full_name": "example-org/example-repo"},
        }

        res = service.handle_workflow_job(payload, delivery_id="deliv-gone")

        assert res == {"action": "deleted", "runner_name": "gcp-runner-p2-1122334455667788"}
        assert len(emitted) == 1
        assert emitted[0]["outcome"] == "completed"
        assert emitted[0]["zone"] == ""
        assert emitted[0]["job_id"] == 502
        assert emitted[0]["run_id"] == 602
        assert emitted[0]["job_url"] == ""
        assert emitted[0]["job_started_at"] == "2026-12-19T11:50:00Z"
        assert emitted[0]["job_completed_at"] == "2026-12-19T11:54:00Z"


class TestPendingMergeDedupeAndFailures:
    """Regression tests for #22: incremental pending merge, 5xx errors, dedupe, and requestId."""

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_process_pending_state_preserves_concurrent_webhook_appends(
        self, mock_gh_class, mock_gc_class, tmp_path
    ):
        from app.services.pool_service import PoolStore
        import time

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-p1",
                        "zones": ["us-central1-a"],
                        "weight": 100,
                        "enabled": True,
                    }
                ]
            }
        )
        now = time.time()
        store.mutate_pending(
            lambda d: d["inflight_ops"].append(
                {
                    "op_name": "op-1",
                    "pool_key": "p1",
                    "project_id": "example-p1",
                    "zone": "us-central1-a",
                    "instance_name": "gcp-runner-p1-1111111111111111",
                    "runner_id": 11,
                    "template_name": "gcp-mid",
                    "repo": "owner/repo",
                    "org": None,
                    "app_key": "default",
                    "job_id": 101,
                    "created_at": now,
                }
            )
        )

        def _inspect_and_simulate_concurrent_webhook(op_name, project_id=None, zone=None):
            # While reconcile inspects op-1, a concurrent webhook appends op-2 and retry-555.
            store.mutate_pending(
                lambda d: (
                    d["inflight_ops"].append(
                        {
                            "op_name": "op-2",
                            "pool_key": "p1",
                            "project_id": "example-p1",
                            "zone": "us-central1-a",
                            "instance_name": "gcp-runner-p1-2222222222222222",
                            "runner_id": 22,
                            "template_name": "gcp-mid",
                            "repo": "owner/repo",
                            "org": None,
                            "app_key": "default",
                            "job_id": 202,
                            "created_at": now,
                        }
                    ),
                    d["queued_retries"].append(
                        {
                            "template_name": "gcp-std",
                            "repo": "owner/repo",
                            "org": None,
                            "app_key": "default",
                            "job_id": 555,
                            "created_at": now,
                        }
                    ),
                )
            )
            return {"name": op_name, "status": "DONE", "error": None, "errors": []}

        mock_gc_class.return_value.get_zone_operation.side_effect = _inspect_and_simulate_concurrent_webhook
        service = WebhookService(pool_store=store)
        service._process_pending_state({"default": mock_gh_class.return_value}, mock_gh_class.return_value, now)

        pending_after, _ = store.load_pending()
        assert [op["op_name"] for op in pending_after["inflight_ops"]] == ["op-2"]
        assert [r["job_id"] for r in pending_after["queued_retries"]] == [555]

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_queued_retry_persistence_failure_propagates(self, _mock_gh_class, _mock_gc_class, tmp_path):
        from app.services.pool_service import PoolStore

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-p1",
                        "zones": ["us-central1-a"],
                        "weight": 100,
                        "enabled": False,
                    }
                ]
            }
        )
        store.mutate_pending = Mock(side_effect=RuntimeError("GCS write failed (503)"))
        service = WebhookService(pool_store=store)
        payload = {
            "action": "queued",
            "workflow_job": {"id": 9001, "labels": ["gcp-mid"]},
            "repository": {"full_name": "owner/repo"},
        }
        with pytest.raises(RuntimeError, match="GCS write failed"):
            service.handle_workflow_job(payload, delivery_id="deliv-gcs-err")

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_duplicate_queued_webhook_dedupes_in_memory_and_inflight(
        self, mock_gh_class, mock_gc_class, tmp_path
    ):
        from app.services.pool_service import PoolStore
        from app.services.webhook_service import clear_webhook_caches
        import uuid

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-p1",
                        "zones": ["us-central1-a"],
                        "weight": 100,
                        "enabled": True,
                    }
                ]
            }
        )
        mock_gh_class.return_value.generate_jit_config.return_value = ("jit-1", 42)
        tpl = Mock(name="gcp-mid-20260101000000", self_link="https://tpl")
        tpl.name = "gcp-mid-20260101000000"
        mock_gc = mock_gc_class.return_value
        mock_gc.find_template.return_value = tpl
        mock_gc.new_instance_name.return_value = "gcp-runner-p1-aaaa1111bbbb2222"
        mock_gc.create_runner_instance.return_value = "gcp-runner-p1-aaaa1111bbbb2222"
        mock_gc.last_operation_name = "op-dedupe-1"

        payload = {
            "action": "queued",
            "workflow_job": {"id": 777, "labels": ["gcp-mid"]},
            "repository": {"full_name": "owner/repo"},
        }

        service = WebhookService(pool_store=store)
        first = service.handle_workflow_job(payload, delivery_id="d1")
        second = service.handle_workflow_job(payload, delivery_id="d1-retry")

        assert first == {"action": "created", "runner_name": "gcp-runner-p1-aaaa1111bbbb2222"}
        assert second == {"action": "deduped", "runner_name": "gcp-runner-p1-aaaa1111bbbb2222"}
        assert mock_gc.create_runner_instance.call_count == 1
        req_id = mock_gc.create_runner_instance.call_args.kwargs["request_id"]
        assert uuid.UUID(req_id).version == 4

        # Even after a cold start (in-memory claims cleared), pending inflight op prevents duplicate spawn.
        clear_webhook_caches()
        third = service.handle_workflow_job(payload, delivery_id="d1-after-restart")
        assert third == {"action": "deduped", "runner_name": "gcp-runner-p1-aaaa1111bbbb2222"}
        assert mock_gc.create_runner_instance.call_count == 1

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_timeout_during_jit_queues_retry_and_reconcile_without_job_id_does_not_duplicate(
        self, mock_gh_class, mock_gc_class, tmp_path
    ):
        from app.services.pool_service import PoolStore
        import time

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-p1",
                        "zones": ["us-central1-a"],
                        "weight": 100,
                        "enabled": True,
                    }
                ]
            }
        )
        tpl = Mock(name="gcp-mid-20260101000000", self_link="https://tpl")
        tpl.name = "gcp-mid-20260101000000"
        mock_gc_class.return_value.find_template.return_value = tpl
        mock_gc_class.return_value.new_instance_name.return_value = "gcp-runner-p1-1111222233334444"
        mock_gh_class.return_value.generate_jit_config.side_effect = TimeoutError("Webhook deadline exceeded")

        service = WebhookService(pool_store=store)
        res = service.handle_workflow_job(
            {
                "action": "queued",
                "workflow_job": {"labels": ["gcp-mid"]},
                "repository": {"full_name": "owner/repo"},
            },
            delivery_id="d-timeout-jit",
        )
        assert res == {"action": "queued", "runner_name": None}
        pending_doc, _ = store.load_pending()
        assert len(pending_doc["queued_retries"]) == 1

        # Reconcile tick when spawn still fails must not double-append job_id=None retry entries.
        service._process_pending_state({"default": mock_gh_class.return_value}, mock_gh_class.return_value, time.time())
        pending_after, _ = store.load_pending()
        assert len(pending_after["queued_retries"]) == 1

    @patch("app.services.webhook_service.load_github_apps")
    @patch("app.services.webhook_service.build_github_client")
    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_reconcile_bounded_duration_uses_nonblocking_spawns_and_preserves_unprocessed_retries(
        self, mock_gh_class, mock_gc_class, mock_build_gh, mock_load_apps, tmp_path
    ):
        from app.services.app_registry import GitHubAppConfig
        from app.services.pool_service import PoolStore
        import time

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-p1",
                        "zones": ["us-central1-a"],
                        "weight": 100,
                        "enabled": True,
                    }
                ]
            }
        )
        now = time.time()
        store.save_pending(
            {
                "inflight_ops": [],
                "queued_retries": [
                    {
                        "template_name": "gcp-mid",
                        "repo": "owner/repo",
                        "org": None,
                        "app_key": "default",
                        "job_id": 101,
                        "created_at": now,
                    },
                    {
                        "template_name": "gcp-mid",
                        "repo": "owner/repo",
                        "org": None,
                        "app_key": "default",
                        "job_id": 102,
                        "created_at": now,
                    },
                ],
                "last_delivery_check_ts": now,
                "last_full_sweep_ts": now,
            }
        )
        mock_load_apps.return_value = [
            GitHubAppConfig(
                key="default",
                app_id="1",
                installation_id="2",
                private_key="PEM",
                webhook_secret="S",
            )
        ]
        gh = Mock()
        gh.get_job_status.return_value = "queued"
        gh.list_runner_jobs_snapshot.return_value = {"queued": [], "in_progress_counts": {}}
        mock_build_gh.return_value = gh

        service = WebhookService(pool_store=store)
        seen_wait_flags = []

        def _fake_spawn(*args, **kwargs):
            seen_wait_flags.append(kwargs.get("wait_for_operation"))
            return "gcp-runner-p1-1111222233334444"

        service._handle_queued_job = Mock(side_effect=_fake_spawn)

        # Zero budget immediately stops retry processing and preserves both queued retries untouched.
        created_expired = service.reconcile_queued_jobs(force_sweep=True, max_duration_seconds=0.0)
        assert created_expired == []
        pending_expired, _ = store.load_pending()
        assert [r["job_id"] for r in pending_expired["queued_retries"]] == [101, 102]

        # Positive bounded budget runs retries with wait_for_operation=False (non-blocking).
        created_bounded = service.reconcile_queued_jobs(force_sweep=False, max_duration_seconds=25.0)
        assert len(created_bounded) == 2
        assert seen_wait_flags == [False, False]
        pending_after, _ = store.load_pending()
        assert pending_after["queued_retries"] == []

        # Bounded sweep also uses wait_for_operation=False and skips listing when already expired.
        seen_wait_flags.clear()
        gh.list_runner_jobs_snapshot.return_value = {
            "queued": [
                {
                    "template": "gcp-mid",
                    "repo": "owner/repo",
                    "org": None,
                    "job_id": 201,
                    "run_id": 301,
                    "job_url": "",
                    "created_at": "2020-01-01T00:00:00Z",
                }
            ],
            "in_progress_counts": {},
        }
        mock_gc_class.return_value.list_runner_status_counts.return_value = ({}, {})

        assert service._sweep_single_app(gh, app_key="default", deadline=time.monotonic() - 1.0) == []
        gh.list_runner_jobs_snapshot.assert_not_called()

        spawned_sweep = service._sweep_single_app(gh, app_key="default", deadline=time.monotonic() + 25.0)
        assert len(spawned_sweep) == 1
        assert seen_wait_flags == [False]


class TestReconcileLroAndSweepHardening:
    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_wait_running_tracks_inflight_without_deleting_jit_or_double_spawning(
        self, mock_gh_class, mock_gc_class, tmp_path
    ):
        """wait_for_operation=True leaving status=RUNNING records inflight_ops and preserves JIT."""
        from app.services.pool_service import PoolStore

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-p1",
                        "zones": ["us-central1-a"],
                        "weight": 100,
                        "enabled": True,
                    },
                    {
                        "key": "p2",
                        "project_id": "example-p2",
                        "zones": ["us-central1-b"],
                        "weight": 100,
                        "enabled": True,
                    },
                ]
            }
        )
        tpl = Mock(name="gcp-mid-20260101000000", self_link="https://tpl")
        tpl.name = "gcp-mid-20260101000000"
        mock_gc = mock_gc_class.return_value
        mock_gc.find_template.return_value = tpl
        mock_gc.new_instance_name.return_value = "gcp-runner-p1-aaaa111122223333"

        def _fake_create(*args, **kwargs):
            mock_gc.last_operation_name = "op-unfinished-wait"
            mock_gc.last_operation_status = "RUNNING"
            return "gcp-runner-p1-aaaa111122223333"

        mock_gc.create_runner_instance.side_effect = _fake_create
        mock_gh = mock_gh_class.return_value
        mock_gh.generate_jit_config.return_value = ("jit-tok", 901)

        service = WebhookService(pool_store=store)
        created = service._handle_queued_job(
            "gcp-mid",
            "owner/repo",
            None,
            delivery_id="reconcile-retry",
            wait_for_operation=True,
            job_id=777,
        )
        assert created == "gcp-runner-p1-aaaa111122223333"
        assert mock_gc.create_runner_instance.call_count == 1
        mock_gh.delete_runner.assert_not_called()
        pending_doc, _ = store.load_pending()
        assert len(pending_doc["inflight_ops"]) == 1
        assert pending_doc["inflight_ops"][0]["op_name"] == "op-unfinished-wait"

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_sweep_counts_unresolved_inflight_ops_and_dedupes_visible_names(
        self, mock_gh_class, mock_gc_class, tmp_path
    ):
        """Unresolved inflight_ops count as booting capacity without double-counting visible VMs."""
        from collections import Counter
        from app.services.pool_service import PoolStore
        import time

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-p1",
                        "zones": ["us-central1-a"],
                        "weight": 100,
                        "enabled": True,
                    }
                ]
            }
        )
        now = time.time()
        store.save_pending(
            {
                "inflight_ops": [
                    {
                        "op_name": "op-invisible",
                        "pool_key": "p1",
                        "project_id": "example-p1",
                        "zone": "us-central1-a",
                        "instance_name": "gcp-runner-p1-1111111111111111",
                        "template_name": "gcp-mid",
                        "app_key": "default",
                        "created_at": now,
                    },
                    {
                        "op_name": "op-already-visible",
                        "pool_key": "p1",
                        "project_id": "example-p1",
                        "zone": "us-central1-a",
                        "instance_name": "gcp-runner-p1-2222222222222222",
                        "template_name": "gcp-mid",
                        "app_key": "default",
                        "created_at": now,
                    },
                ],
                "queued_retries": [],
            }
        )
        gh = mock_gh_class.return_value
        gh.list_runner_jobs_snapshot.return_value = {
            "queued": [
                {"template": "gcp-mid", "repo": "o/r", "org": None, "job_id": 1, "created_at": "2020-01-01T00:00:00Z"},
                {"template": "gcp-mid", "repo": "o/r", "org": None, "job_id": 2, "created_at": "2020-01-01T00:00:00Z"},
                {"template": "gcp-mid", "repo": "o/r", "org": None, "job_id": 3, "created_at": "2020-01-01T00:00:00Z"},
            ],
            "in_progress_counts": Counter(),
        }
        # Only op-already-visible is in live instances; op-invisible is not visible yet.
        # Combined booting capacity = 1 (live) + 1 (invisible inflight) = 2 -> deficit = 3 - 2 = 1.
        # Fails if invisible inflight is ignored (spawns 2) OR if visible inflight is double-counted (spawns 0).
        mock_gc_class.return_value.list_runner_status_snapshot.return_value = {
            "booting": Counter({"gcp-mid": 1}),
            "running": Counter(),
            "names": {"gcp-runner-p1-2222222222222222"},
        }

        service = WebhookService(pool_store=store)
        service._handle_queued_job = Mock(return_value="gcp-runner-deficit-1")

        created, clean = service._sweep_single_app_with_status(gh, app_key="default")
        assert clean is True
        assert created == ["gcp-runner-deficit-1"]
        assert service._handle_queued_job.call_count == 1

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_sweep_normalizes_dotted_runner_labels_and_keeps_raw_label_for_jit(
        self, mock_gh_class, mock_gc_class, tmp_path
    ):
        """Dotted label gcp-ubuntu-24.04 matches gcp-ubuntu-24-04 in GCE counts and passes raw label to JIT."""
        from collections import Counter
        from app.services.pool_service import PoolStore

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-p1",
                        "zones": ["us-central1-a"],
                        "weight": 100,
                        "enabled": True,
                        "allowed_templates": ["gcp-ubuntu-24-04"],
                    }
                ]
            }
        )
        store.save_pending({"inflight_ops": [], "queued_retries": []})

        gh = mock_gh_class.return_value
        gh.list_runner_jobs_snapshot.return_value = {
            "queued": [
                {
                    "template": "gcp-ubuntu-24.04",
                    "repo": "owner/repo",
                    "org": None,
                    "job_id": 10,
                    "created_at": "2020-01-01T00:00:00Z",
                },
                {
                    "template": "gcp-ubuntu-24.04",
                    "repo": "owner/repo",
                    "org": None,
                    "job_id": 11,
                    "created_at": "2020-01-01T00:00:00Z",
                },
            ],
            "in_progress_counts": Counter({"gcp-ubuntu-24.04": 1}),
        }
        # 1 booting + 1 running (matched by 1 in-progress) => 1 unmatched VM, 2 queued jobs => deficit 1.
        mock_gc_class.return_value.list_runner_status_snapshot.return_value = {
            "booting": Counter({"gcp-ubuntu-24-04": 1}),
            "running": Counter({"gcp-ubuntu-24-04": 1}),
            "names": {"gcp-runner-p1-boot", "gcp-runner-p1-run"},
        }
        tpl = Mock(name="gcp-ubuntu-24-04-20260101000001", self_link="https://tpl")
        tpl.name = "gcp-ubuntu-24-04-20260101000001"
        mock_gc_class.return_value.find_template.return_value = tpl
        mock_gc_class.return_value.new_instance_name.return_value = "gcp-runner-p1-new111122223333"
        mock_gc_class.return_value.create_runner_instance.return_value = "gcp-runner-p1-new111122223333"
        mock_gc_class.return_value.last_operation_status = "DONE"
        gh.generate_jit_config.return_value = ("jit-dotted", 55)

        service = WebhookService(pool_store=store)
        created, clean = service._sweep_single_app_with_status(gh, app_key="default")
        assert clean is True
        assert created == ["gcp-runner-p1-new111122223333"]
        # Raw dotted GitHub label must be passed to generate_jit_config!
        assert gh.generate_jit_config.call_args.args[1] == ["gcp-ubuntu-24.04"]

    @patch("app.services.webhook_service.load_github_apps")
    @patch("app.services.webhook_service.build_github_client")
    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_partial_zone_list_failure_fails_closed_and_advances_sweep_ts_per_app(
        self, mock_gh_class, mock_gc_class, mock_build_gh, mock_load_apps, tmp_path
    ):
        """A GCE list error aborts deficit spawn for that app and only clean apps advance last_full_sweep_by_app."""
        from collections import Counter
        from app.services.app_registry import GitHubAppConfig
        from app.services.pool_service import PoolStore
        import time

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-p1",
                        "zones": ["us-central1-a", "us-central1-b"],
                        "weight": 100,
                        "enabled": True,
                    }
                ]
            }
        )
        now = time.time()
        store.save_pending({"inflight_ops": [], "queued_retries": [], "last_delivery_check_ts": now})

        mock_load_apps.return_value = [
            GitHubAppConfig(key="app_fail", app_id="1", installation_id="10", private_key="P", webhook_secret="S"),
            GitHubAppConfig(key="app_ok", app_id="2", installation_id="20", private_key="P", webhook_secret="S"),
        ]
        gh_fail = Mock()
        gh_fail.list_runner_jobs_snapshot.return_value = {
            "queued": [
                {"template": "gcp-mid", "repo": "o/r1", "org": None, "job_id": 1, "created_at": "2020-01-01T00:00:00Z"}
            ],
            "in_progress_counts": Counter(),
        }
        gh_ok = Mock()
        gh_ok.list_runner_jobs_snapshot.return_value = {"queued": [], "in_progress_counts": Counter()}
        mock_build_gh.side_effect = lambda cfg: gh_fail if cfg.key == "app_fail" else gh_ok

        def _flaky_snapshot(project_id=None, zone=None, app_key=None):
            if zone == "us-central1-b":
                raise RuntimeError("zone b unavailable")
            return {"booting": Counter(), "running": Counter(), "names": set()}

        mock_gc_class.return_value.list_runner_status_snapshot.side_effect = _flaky_snapshot

        service = WebhookService(pool_store=store)
        service._handle_queued_job = Mock(return_value="should-not-spawn")
        created = service.reconcile_queued_jobs()

        assert created == []
        service._handle_queued_job.assert_not_called()
        pending_after, _ = store.load_pending()
        assert "app_ok" in pending_after["last_full_sweep_by_app"]
        assert "app_fail" not in pending_after["last_full_sweep_by_app"]
        assert pending_after["last_full_sweep_ts"] == 0.0

        # Add a paused failing pool; tick 2 keeps app_ok throttled while app_fail retries cleanly once zone b heals.
        store.save_config(
            {
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-p1",
                        "zones": ["us-central1-a", "us-central1-b"],
                        "weight": 100,
                        "enabled": True,
                    },
                    {
                        "key": "paused",
                        "project_id": "example-paused",
                        "zones": ["us-central1-c"],
                        "weight": 50,
                        "enabled": False,
                    },
                ]
            }
        )

        def _healed_enabled_paused_broken(project_id=None, zone=None, app_key=None):
            if project_id == "example-paused":
                raise RuntimeError("paused project 403")
            return {"booting": Counter(), "running": Counter(), "names": set()}

        mock_gc_class.return_value.list_runner_status_snapshot.side_effect = _healed_enabled_paused_broken
        service._handle_queued_job = Mock(return_value="gcp-runner-p1-healed")
        created_tick2 = service.reconcile_queued_jobs()
        assert created_tick2 == ["gcp-runner-p1-healed"]
        assert gh_ok.list_runner_jobs_snapshot.call_count == 1  # still throttled
        assert gh_fail.list_runner_jobs_snapshot.call_count == 2  # retried & succeeded
        pending_tick2, _ = store.load_pending()
        assert "app_fail" in pending_tick2["last_full_sweep_by_app"]
        assert pending_tick2["last_full_sweep_ts"] > 0.0

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_non_persistent_reconcile_throttles_repeat_sweeps_unless_forced(self, mock_gh_class, mock_gc_class):
        """Non-persistent reconcile throttles back-to-back ticks unless force_sweep=True."""
        from collections import Counter

        gh = mock_gh_class.return_value
        gh.list_runner_jobs_snapshot.return_value = {"queued": [], "in_progress_counts": Counter()}

        service = WebhookService()
        assert service.reconcile_queued_jobs() == []
        assert gh.list_runner_jobs_snapshot.call_count == 1

        # Second call within FULL_SWEEP_INTERVAL_SECONDS is throttled.
        assert service.reconcile_queued_jobs() == []
        assert gh.list_runner_jobs_snapshot.call_count == 1

        # force_sweep=True bypasses the throttle.
        assert service.reconcile_queued_jobs(force_sweep=True) == []
        assert gh.list_runner_jobs_snapshot.call_count == 2

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_project_quota_exceeded_skips_remaining_zones_in_same_project_loop(
        self, mock_gh_class, mock_gc_class, tmp_path
    ):
        """QUOTA_EXCEEDED in project-a/zone-b skips project-a/zone-c immediately and moves to project-b."""
        from app.clients.gcloud_client import GCEApiError
        from app.services.pool_service import PoolStore

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {
                        "key": "pa",
                        "project_id": "example-proj-a",
                        "zones": ["us-central1-b", "us-central1-c"],
                        "weight": 1000,
                        "enabled": True,
                    },
                    {
                        "key": "pb",
                        "project_id": "example-proj-b",
                        "zones": ["us-central1-a"],
                        "weight": 1,
                        "enabled": True,
                    },
                ]
            }
        )
        tpl = Mock(name="gcp-mid-20260101000000", self_link="https://tpl")
        tpl.name = "gcp-mid-20260101000000"
        mock_gc = mock_gc_class.return_value
        mock_gc.find_template.return_value = tpl
        mock_gc.new_instance_name.side_effect = ["gcp-runner-pa-1111222233334444", "gcp-runner-pb-5555666677778888"]
        mock_gc.last_operation_status = "DONE"
        mock_gh = mock_gh_class.return_value
        mock_gh.generate_jit_config.side_effect = [("jit-1", 11), ("jit-2", 22)]

        attempted_targets = []

        def _create_side_effect(*args, **kwargs):
            attempted_targets.append((kwargs["project_id"], kwargs["zone"]))
            if kwargs["project_id"] == "example-proj-a":
                raise GCEApiError(status_code=403, reason="QUOTA_EXCEEDED", message="Quota CPUS exceeded")
            return "gcp-runner-pb-5555666677778888"

        mock_gc.create_runner_instance.side_effect = _create_side_effect

        # Force deterministic order: pa/zone-b, pa/zone-c, pb/zone-a
        pools = store.get_pools(include_archived=False)
        pa, pb = pools[0], pools[1]
        ordered = [(pa, "us-central1-b"), (pa, "us-central1-c"), (pb, "us-central1-a")]

        service = WebhookService(pool_store=store)
        with patch("app.services.webhook_service.select_targets", return_value=ordered):
            result = service._handle_queued_job("gcp-mid", "owner/repo", None, delivery_id="d-quota", job_id=909)

        assert result == "gcp-runner-pb-5555666677778888"
        assert attempted_targets == [("example-proj-a", "us-central1-b"), ("example-proj-b", "us-central1-a")]
        assert mock_gh.generate_jit_config.call_count == 2


class TestRedeliveryWatermarksAndBlindGap:
    @patch("app.clients.github_client.requests.post")
    @patch("app.clients.github_client.requests.get")
    @patch("app.services.webhook_service.load_github_apps")
    @patch("app.services.webhook_service.build_github_client")
    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_failure_10s_before_tick1_is_skipped_then_redelivered_on_tick2(
        self, mock_gh_class, mock_gc_class, mock_build_gh, mock_load_apps, mock_req_get, mock_req_post, tmp_path
    ):
        """A failure at t1 - 10s (> cutoff) is skipped on tick 1 and recovered on tick 2."""
        from collections import Counter
        from datetime import datetime, timezone
        from app.clients.github_client import GitHubClient
        from app.services.app_registry import GitHubAppConfig
        from app.services.pool_service import PoolStore

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {"key": "p1", "project_id": "example-p1", "zones": ["us-central1-a"], "weight": 100, "enabled": True}
                ]
            }
        )
        t1 = 1_800_000_000.0
        t2 = t1 + 300.0
        store.save_pending({"inflight_ops": [], "queued_retries": [], "last_full_sweep_ts": t2})

        fail_iso = datetime.fromtimestamp(t1 - 10.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        delivery_resp = Mock()
        delivery_resp.links = {}
        delivery_resp.json.return_value = [
            {
                "id": 9001,
                "guid": "guid-blind-gap",
                "event": "workflow_job",
                "status_code": None,
                "redelivery": False,
                "delivered_at": fail_iso,
            }
        ]
        mock_req_get.return_value = delivery_resp
        mock_req_post.return_value = Mock()

        real_gh = GitHubClient(app_id="1", installation_id="10", private_key="PEM", app_key="app1")
        real_gh._generate_jwt = Mock(return_value="JWT")
        real_gh.list_runner_jobs_snapshot = Mock(return_value={"queued": [], "in_progress_counts": Counter()})
        mock_load_apps.return_value = [
            GitHubAppConfig(key="app1", app_id="1", installation_id="10", private_key="PEM", webhook_secret="S")
        ]
        mock_build_gh.return_value = real_gh

        service = WebhookService(pool_store=store)

        # Tick 1 at t1: delivery at t1 - 10s is > cutoff (t1 - 20s), so skipped; watermark saves t1 - 20s.
        with patch("app.services.webhook_service.time.time", return_value=t1), patch(
            "app.clients.github_client.datetime"
        ) as mock_dt:
            mock_dt.now.return_value = datetime.fromtimestamp(t1, tz=timezone.utc)
            mock_dt.fromisoformat = datetime.fromisoformat
            service.reconcile_queued_jobs()

        assert mock_req_post.call_count == 0
        pending_after_t1, _ = store.load_pending()
        assert pending_after_t1["delivery_watermarks"]["app1"] == t1 - 20.0

        # Tick 2 at t2: since = (t1 - 20s) - 2s = t1 - 22s <= t1 - 10s <= t2 - 20s -> redelivered!
        with patch("app.services.webhook_service.time.time", return_value=t2), patch(
            "app.clients.github_client.datetime"
        ) as mock_dt:
            mock_dt.now.return_value = datetime.fromtimestamp(t2, tz=timezone.utc)
            mock_dt.fromisoformat = datetime.fromisoformat
            service.reconcile_queued_jobs()

        mock_req_post.assert_called_once()
        assert mock_req_post.call_args.args[0].endswith("/app/hook/deliveries/9001/attempts")
        pending_after_t2, _ = store.load_pending()
        assert pending_after_t2["delivery_watermarks"]["app1"] == t2 - 20.0
        assert pending_after_t2["redelivery_attempts"]["app1"]["guid-blind-gap"]["count"] == 1

    @patch("app.services.webhook_service.load_github_apps")
    @patch("app.services.webhook_service.build_github_client")
    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_per_app_delivery_watermark_isolates_app_failure(
        self, mock_gh_class, mock_gc_class, mock_build_gh, mock_load_apps, tmp_path
    ):
        """Legacy watermark migrates safely on partial failure; failed App A keeps its watermark while App B advances."""
        from collections import Counter
        from app.services.app_registry import GitHubAppConfig
        from app.services.pool_service import PoolStore

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {"key": "p1", "project_id": "example-p1", "zones": ["us-central1-a"], "weight": 100, "enabled": True}
                ]
            }
        )
        t1 = 1_800_000_000.0
        legacy_wm = t1 - 400.0
        # Start with legacy scalar only (pre-upgrade pending.json) to verify migration preserves app_a's watermark!
        store.save_pending(
            {
                "inflight_ops": [],
                "queued_retries": [],
                "last_delivery_check_ts": legacy_wm,
                "last_full_sweep_ts": t1 + 1000.0,
            }
        )
        mock_load_apps.return_value = [
            GitHubAppConfig(key="app_a", app_id="1", installation_id="10", private_key="P", webhook_secret="S"),
            GitHubAppConfig(key="app_b", app_id="2", installation_id="20", private_key="P", webhook_secret="S"),
        ]
        gh_a = Mock()
        gh_a.redeliver_failed_webhooks.side_effect = RuntimeError("GitHub 502 for app_a")
        gh_a.list_runner_jobs_snapshot.return_value = {"queued": [], "in_progress_counts": Counter()}
        gh_b = Mock()
        gh_b.redeliver_failed_webhooks.return_value = [42]
        gh_b.last_delivery_cutoff = t1 - 20.0
        gh_b.list_runner_jobs_snapshot.return_value = {"queued": [], "in_progress_counts": Counter()}
        mock_build_gh.side_effect = lambda cfg: gh_a if cfg.key == "app_a" else gh_b

        service = WebhookService(pool_store=store)
        with patch("app.services.webhook_service.time.time", return_value=t1):
            service.reconcile_queued_jobs()

        pending_after, _ = store.load_pending()
        assert pending_after["delivery_watermarks"]["app_a"] == legacy_wm
        assert pending_after["delivery_watermarks"]["app_b"] == t1 - 20.0
        assert pending_after["last_delivery_check_ts"] == legacy_wm
        gh_b.redeliver_failed_webhooks.assert_called_once()
        assert gh_b.redeliver_failed_webhooks.call_args.args[0] == legacy_wm - 2.0

        # Next tick 60s later retries app_a from legacy_wm - 2.0 while keeping app_b throttled.
        gh_a.redeliver_failed_webhooks.side_effect = None
        gh_a.redeliver_failed_webhooks.return_value = [99]
        gh_a.last_delivery_cutoff = (t1 + 60.0) - 20.0
        with patch("app.services.webhook_service.time.time", return_value=t1 + 60.0):
            service.reconcile_queued_jobs()

        assert gh_a.redeliver_failed_webhooks.call_count == 2
        assert gh_a.redeliver_failed_webhooks.call_args.args[0] == legacy_wm - 2.0
        assert gh_b.redeliver_failed_webhooks.call_count == 1
        pending_tick2, _ = store.load_pending()
        assert pending_tick2["delivery_watermarks"]["app_a"] == t1 + 40.0
        assert pending_tick2["delivery_watermarks"]["app_b"] == t1 - 20.0
        assert pending_tick2["last_delivery_check_ts"] == t1 - 20.0

    @patch("app.services.webhook_service.load_github_apps")
    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_reconcile_skips_when_cross_instance_lease_held(
        self, mock_gh_class, mock_gc_class, mock_load_apps, tmp_path
    ):
        """reconcile_queued_jobs skips cleanly when another instance holds reconcile_lease.json."""
        from app.services.pool_service import PoolStore
        import time

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {"key": "p1", "project_id": "example-p1", "zones": ["us-central1-a"], "weight": 100, "enabled": True}
                ]
            }
        )
        ok, _ = store.try_acquire_reconcile_lease("peer-instance", ttl_seconds=150.0, now=time.time())
        assert ok is True

        service = WebhookService(pool_store=store)
        assert service.reconcile_queued_jobs(force_sweep=True) == []
        mock_load_apps.assert_not_called()

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_cross_instance_job_claims_dedupe_webhooks_retries_sweeps_and_release_on_failure(
        self, mock_gh_class, mock_gc_class, tmp_path
    ):
        """Shared claims/ dedupe across separate container instances and release cleanly on failures."""
        from collections import Counter
        from app.services.pool_service import PoolStore
        from app.services.webhook_service import clear_webhook_caches
        import time

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-p1",
                        "zones": ["us-central1-a"],
                        "weight": 100,
                        "enabled": True,
                    }
                ]
            }
        )
        tpl = Mock(name="gcp-mid-20260101000000", self_link="https://tpl")
        tpl.name = "gcp-mid-20260101000000"
        mock_gc = mock_gc_class.return_value
        mock_gc.find_template.return_value = tpl
        mock_gc.new_instance_name.side_effect = [
            "gcp-runner-p1-aaaa1111bbbb2222",
            "gcp-runner-p1-cccc3333dddd4444",
            "gcp-runner-p1-eeee5555ffff6666",
        ]
        mock_gc.create_runner_instance.side_effect = [
            "gcp-runner-p1-aaaa1111bbbb2222",
            "gcp-runner-p1-cccc3333dddd4444",
            "gcp-runner-p1-eeee5555ffff6666",
        ]
        mock_gc.last_operation_name = ""
        mock_gc.last_operation_status = "DONE"
        mock_gh = mock_gh_class.return_value
        mock_gh.generate_jit_config.return_value = ("jit-tok", 101)

        payload = {
            "action": "queued",
            "workflow_job": {"id": 5001, "labels": ["gcp-mid"]},
            "repository": {"full_name": "owner/repo"},
        }

        # Container A spawns job 5001; inflight_ops is empty, yet Container B still dedupes via claims/.
        svc_a = WebhookService(pool_store=store)
        res_a = svc_a.handle_workflow_job(payload, delivery_id="d-a")
        assert res_a == {"action": "created", "runner_name": "gcp-runner-p1-aaaa1111bbbb2222"}

        clear_webhook_caches()  # simulate second Cloud Run container with empty local cache
        svc_b = WebhookService(pool_store=store)
        res_b = svc_b.handle_workflow_job(payload, delivery_id="d-b")
        assert res_b == {"action": "deduped", "runner_name": "gcp-runner-p1-aaaa1111bbbb2222"}
        assert mock_gc.create_runner_instance.call_count == 1

        # Sweep also skips job 5001 because its shared claim is already finalized.
        mock_gh.list_runner_jobs_snapshot.return_value = {
            "queued": [
                {
                    "template": "gcp-mid",
                    "repo": "owner/repo",
                    "org": None,
                    "job_id": 5001,
                    "created_at": "2020-01-01T00:00:00Z",
                }
            ],
            "in_progress_counts": Counter(),
        }
        mock_gc.list_runner_status_snapshot.return_value = {"booting": Counter(), "running": Counter(), "names": set()}
        sweep_created, clean = svc_b._sweep_single_app_with_status(mock_gh, app_key="default")
        assert sweep_created == [] and clean is True
        assert mock_gc.create_runner_instance.call_count == 1

        # If an inflight GCE op for job 5001 fails asynchronously, _process_pending_state releases the
        # failed runner's claim and immediately retries with a replacement VM!
        now = time.time()
        store.save_pending(
            {
                "inflight_ops": [
                    {
                        "op_name": "op-fail-5001",
                        "pool_key": "p1",
                        "project_id": "example-p1",
                        "zone": "us-central1-a",
                        "instance_name": "gcp-runner-p1-aaaa1111bbbb2222",
                        "runner_id": 101,
                        "template_name": "gcp-mid",
                        "repo": "owner/repo",
                        "org": None,
                        "app_key": "default",
                        "job_id": 5001,
                        "created_at": now,
                    }
                ],
                "queued_retries": [],
            }
        )
        mock_gc.get_zone_operation.return_value = {
            "name": "op-fail-5001",
            "status": "DONE",
            "error": RuntimeError("ZONE_RESOURCE_POOL_EXHAUSTED"),
        }
        mock_gh.get_job_status.return_value = "queued"
        retried = svc_b._process_pending_state({"default": mock_gh}, mock_gh, now)
        assert retried == ["gcp-runner-p1-cccc3333dddd4444"]
        assert mock_gc.create_runner_instance.call_count == 2

        # When webhook exhausts pools (instance_name=None), its claim is released so retry picks it up.
        store.save_config(
            {
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-p1",
                        "zones": ["us-central1-a"],
                        "weight": 100,
                        "enabled": False,
                    }
                ]
            }
        )
        clear_webhook_caches()
        res_queued = svc_a.handle_workflow_job(
            {
                "action": "queued",
                "workflow_job": {"id": 5002, "labels": ["gcp-mid"]},
                "repository": {"full_name": "owner/repo"},
            },
            delivery_id="d-exhaust",
        )
        assert res_queued == {"action": "queued", "runner_name": None}

        # Re-enable pool: reconcile retry acquires released claim and spawns job 5002 cleanly.
        store.save_config(
            {
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-p1",
                        "zones": ["us-central1-a"],
                        "weight": 100,
                        "enabled": True,
                    }
                ]
            }
        )
        retried_5002 = svc_b._process_pending_state({"default": mock_gh}, mock_gh, time.time())
        assert retried_5002 == ["gcp-runner-p1-eeee5555ffff6666"]

    @patch("app.services.webhook_service.load_github_apps")
    @patch("app.services.webhook_service.build_github_client")
    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_reconcile_renews_lease_and_aborts_cleanly_when_lease_lost(
        self, mock_gh_class, mock_gc_class, mock_build_gh, mock_load_apps, tmp_path
    ):
        """Long-running reconcile renews lease every 60s and aborts without releasing if renewal fails."""
        from collections import Counter
        from app.services.app_registry import GitHubAppConfig
        from app.services.pool_service import PoolStore
        import time

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {"key": "p1", "project_id": "example-p1", "zones": ["us-central1-a"], "weight": 100, "enabled": True}
                ]
            }
        )
        now = time.time()
        store.save_pending(
            {
                "inflight_ops": [],
                "queued_retries": [
                    {
                        "template_name": "gcp-mid",
                        "repo": "o/r",
                        "org": None,
                        "app_key": "default",
                        "job_id": 801,
                        "created_at": now,
                    },
                    {
                        "template_name": "gcp-mid",
                        "repo": "o/r",
                        "org": None,
                        "app_key": "default",
                        "job_id": 802,
                        "created_at": now,
                    },
                ],
                "last_delivery_check_ts": 0.0,
                "last_full_sweep_ts": 0.0,
            }
        )
        mock_load_apps.return_value = [
            GitHubAppConfig(key="default", app_id="1", installation_id="10", private_key="P", webhook_secret="S")
        ]
        gh = Mock()
        gh.get_job_status.return_value = "queued"
        gh.redeliver_failed_webhooks.return_value = []
        gh.list_runner_jobs_snapshot.return_value = {"queued": [], "in_progress_counts": Counter()}
        mock_build_gh.return_value = gh

        # Fake monotonic clock that jumps by 70s after the first retry, triggering renewal on retry 2.
        mono_val = [1000.0]
        service = WebhookService(pool_store=store)

        def _spawn_and_advance(*args, **kwargs):
            mono_val[0] += 70.0
            return f"gcp-runner-p1-{kwargs.get('job_id')}"

        service._handle_queued_job = Mock(side_effect=_spawn_and_advance)

        # Spy on renew_reconcile_lease and release_reconcile_lease:
        # 1st renewal succeeds; 2nd renewal (before delivery check) fails (lease stolen).
        orig_renew = store.renew_reconcile_lease
        renew_calls = []

        def _renew_side_effect(owner_id, expected_generation, **kwargs):
            renew_calls.append(expected_generation)
            if len(renew_calls) == 1:
                return orig_renew(owner_id, expected_generation, **kwargs)
            return False, None

        store.renew_reconcile_lease = Mock(side_effect=_renew_side_effect)
        store.release_reconcile_lease = Mock(wraps=store.release_reconcile_lease)

        with patch("app.services.webhook_service.time.monotonic", side_effect=lambda: mono_val[0]):
            created = service.reconcile_queued_jobs(force_sweep=True, max_duration_seconds=300.0)

        # Both retries ran (1st renewal succeeded before retry 2), then 2nd renewal failed before
        # delivery check/sweep so neither ran, and release_reconcile_lease was NOT called on the lost lease.
        assert created == ["gcp-runner-p1-801", "gcp-runner-p1-802"]
        assert len(renew_calls) == 2
        assert renew_calls[1] != renew_calls[0]
        gh.redeliver_failed_webhooks.assert_not_called()
        gh.list_runner_jobs_snapshot.assert_not_called()
        store.release_reconcile_lease.assert_not_called()

    @patch("app.services.webhook_service.load_github_apps")
    @patch("app.services.webhook_service.build_github_client")
    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_reconcile_holds_watermark_on_truncated_delivery_scan_while_persisting_guid_attempts(
        self, mock_gh_class, mock_gc_class, mock_build_gh, mock_load_apps, tmp_path
    ):
        # When last_delivery_cutoff is None (pagination truncated):
        # 1) If the forced fallback sweep fails, delivery_watermarks stays held while guid_attempts persist.
        # 2) Once the forced fallback sweep succeeds cleanly (bypassing 15-min throttle), watermark advances
        #    so bursty apps cannot livelock permanently.
        from collections import Counter
        from app.services.app_registry import GitHubAppConfig
        from app.services.pool_service import PoolStore

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {"key": "p1", "project_id": "example-p1", "zones": ["us-central1-a"], "weight": 100, "enabled": True}
                ]
            }
        )
        t1 = 1_800_000_000.0
        old_wm = t1 - 600.0
        store.save_pending(
            {
                "inflight_ops": [],
                "queued_retries": [],
                "delivery_watermarks": {"app1": old_wm},
                "last_delivery_check_ts": old_wm,
                "last_full_sweep_by_app": {"app1": t1 - 60.0},
                "last_full_sweep_ts": t1 - 60.0,
            }
        )
        mock_load_apps.return_value = [
            GitHubAppConfig(key="app1", app_id="1", installation_id="10", private_key="P", webhook_secret="S")
        ]
        gh = Mock()
        gh.last_delivery_cutoff = None
        gh.last_delivery_post_sweep_cutoff = t1 - 20.0
        gh.list_runner_jobs_snapshot.side_effect = RuntimeError("temporary GitHub 502 during sweep")

        def _fake_truncated_redeliver(since, attempted, guid_attempts=None):
            if isinstance(guid_attempts, dict):
                guid_attempts["guid-partial-ok"] = 1
            return [777]

        gh.redeliver_failed_webhooks.side_effect = _fake_truncated_redeliver
        mock_build_gh.return_value = gh

        service = WebhookService(pool_store=store)
        with patch("app.services.webhook_service.time.time", return_value=t1):
            service.reconcile_queued_jobs()

        # Sweep was forced despite fresh last_full_sweep_by_app, failed -> watermark stays held, guid_attempts persisted.
        assert gh.list_runner_jobs_snapshot.call_count == 1
        pending_after_fail, _ = store.load_pending()
        assert pending_after_fail["delivery_watermarks"]["app1"] == old_wm
        assert pending_after_fail["redelivery_attempts"]["app1"]["guid-partial-ok"]["count"] == 1

        # Next tick: fallback sweep succeeds cleanly -> watermark advances to post-sweep cutoff (no livelock).
        gh.list_runner_jobs_snapshot.side_effect = None
        gh.list_runner_jobs_snapshot.return_value = {"queued": [], "in_progress_counts": Counter()}
        with patch("app.services.webhook_service.time.time", return_value=t1 + 60.0):
            service.reconcile_queued_jobs()

        assert gh.list_runner_jobs_snapshot.call_count == 2
        pending_after_ok, _ = store.load_pending()
        assert pending_after_ok["delivery_watermarks"]["app1"] == t1 - 20.0

    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_sweep_skips_already_claimed_booting_job_without_starving_missed_job(
        self, mock_gh_class, mock_gc_class, tmp_path
    ):
        """When job_1 is already claimed with a booting VM and job_2 missed its webhook, deficit=1 spawns job_2."""
        from collections import Counter
        from app.services.pool_service import PoolStore
        import time

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-p1",
                        "zones": ["us-central1-a"],
                        "weight": 100,
                        "enabled": True,
                    }
                ]
            }
        )
        store.save_pending({"inflight_ops": [], "queued_retries": []})

        # job_1 was already spawned via webhook and its VM is booting in GCE.
        ok1, gen1, _ = store.try_acquire_job_claim("default", "owner/repo", 6001, ttl_seconds=90.0, now=time.time())
        assert ok1 is True
        store.finalize_job_claim(
            "default",
            "owner/repo",
            6001,
            "gcp-runner-p1-1111111111111111",
            expected_generation=gen1,
            ttl_seconds=1800.0,
        )

        gh = mock_gh_class.return_value
        gh.list_runner_jobs_snapshot.return_value = {
            "queued": [
                {
                    "template": "gcp-mid",
                    "repo": "owner/repo",
                    "org": None,
                    "job_id": 6001,
                    "created_at": "2020-01-01T00:00:00Z",
                },
                {
                    "template": "gcp-mid",
                    "repo": "owner/repo",
                    "org": None,
                    "job_id": 6002,
                    "created_at": "2020-01-01T00:00:00Z",
                },
            ],
            "in_progress_counts": Counter(),
        }
        mock_gc_class.return_value.list_runner_status_snapshot.return_value = {
            "booting": Counter({"gcp-mid": 1}),
            "running": Counter(),
            "names": {"gcp-runner-p1-1111111111111111"},
        }

        service = WebhookService(pool_store=store)
        service._handle_queued_job = Mock(return_value="gcp-runner-p1-2222222222222222")

        created, clean = service._sweep_single_app_with_status(gh, app_key="default")
        assert clean is True
        assert created == ["gcp-runner-p1-2222222222222222"]
        service._handle_queued_job.assert_called_once()
        assert service._handle_queued_job.call_args.kwargs["job_id"] == 6002

    @patch("app.services.webhook_service.AnalyticsService")
    @patch("app.services.webhook_service.load_github_apps")
    @patch("app.services.webhook_service.build_github_client")
    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_scheduled_vs_interactive_reconcile_wait_and_analytics_prune(
        self, mock_gh_class, mock_gc_class, mock_build_gh, mock_load_apps, mock_analytics_cls, tmp_path
    ):
        """Scheduled 150s reconcile uses wait_for_operation=True (>=40s left) and prunes; interactive skips both."""
        from collections import Counter
        from app.services.app_registry import GitHubAppConfig
        from app.services.pool_service import PoolStore
        import time

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "analytics_firestore_enabled": True,
                "pools": [
                    {"key": "p1", "project_id": "example-p1", "zones": ["us-central1-a"], "weight": 100, "enabled": True}
                ],
            }
        )
        now = time.time()
        store.save_pending(
            {
                "inflight_ops": [],
                "queued_retries": [
                    {
                        "template_name": "gcp-mid",
                        "repo": "o/r",
                        "org": None,
                        "app_key": "default",
                        "job_id": 7001,
                        "created_at": now,
                    }
                ],
                "last_delivery_check_ts": now,
                "last_full_sweep_ts": now,
            }
        )
        mock_load_apps.return_value = [
            GitHubAppConfig(key="default", app_id="1", installation_id="10", private_key="P", webhook_secret="S")
        ]
        gh = Mock()
        gh.get_job_status.return_value = "queued"
        gh.list_runner_jobs_snapshot.return_value = {"queued": [], "in_progress_counts": Counter()}
        mock_build_gh.return_value = gh

        service = WebhookService(pool_store=store)
        seen_waits = []

        def _fake_spawn(*args, **kwargs):
            seen_waits.append(kwargs.get("wait_for_operation"))
            return "gcp-runner-p1-scheduled"

        service._handle_queued_job = Mock(side_effect=_fake_spawn)

        # Scheduled 150s tick (non-interactive): wait_for_operation=True and maybe_prune() runs.
        res_sched = service.reconcile_queued_jobs(force_sweep=False, max_duration_seconds=150.0)
        assert res_sched == ["gcp-runner-p1-scheduled"]
        assert seen_waits == [True]
        mock_analytics_cls.return_value.maybe_prune.assert_called_once()

        # Interactive /admin/reconcile tick (25s, interactive=True): wait_for_operation=False and skips maybe_prune().
        mock_analytics_cls.return_value.maybe_prune.reset_mock()
        seen_waits.clear()
        store.save_pending(
            {
                "inflight_ops": [],
                "queued_retries": [
                    {
                        "template_name": "gcp-mid",
                        "repo": "o/r",
                        "org": None,
                        "app_key": "default",
                        "job_id": 7002,
                        "created_at": now,
                    }
                ],
                "last_delivery_check_ts": now,
                "last_full_sweep_ts": now,
            }
        )
        res_inter = service.reconcile_queued_jobs(force_sweep=False, max_duration_seconds=25.0, interactive=True)
        assert res_inter == ["gcp-runner-p1-scheduled"]
        assert seen_waits == [False]
        mock_analytics_cls.return_value.maybe_prune.assert_not_called()

    @patch("app.services.webhook_service.AnalyticsService")
    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_job_claim_finalizes_before_recording_inflight_op_and_deferred_analytics(
        self, mock_gh_class, mock_gc_class, mock_analytics_cls, tmp_path
    ):
        """claims/*.json must have status=spawned and runner_name BEFORE inflight_ops or analytics run."""
        from app.services.pool_service import PoolStore
        import json

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "analytics_firestore_enabled": True,
                "pools": [
                    {
                        "key": "p1",
                        "project_id": "example-p1",
                        "zones": ["us-central1-a"],
                        "weight": 100,
                        "enabled": True,
                    }
                ],
            }
        )
        tpl = Mock(name="gcp-mid-20260101000000", self_link="https://tpl")
        tpl.name = "gcp-mid-20260101000000"
        mock_gc = mock_gc_class.return_value
        mock_gc.find_template.return_value = tpl
        mock_gc.new_instance_name.return_value = "gcp-runner-p1-ordered11112222"
        mock_gc.create_runner_instance.return_value = "gcp-runner-p1-ordered11112222"
        mock_gc.last_operation_name = "op-order-1"
        mock_gc.last_operation_status = "RUNNING"
        mock_gh_class.return_value.generate_jit_config.return_value = ("jit-order", 88)

        observed = []
        claim_path = tmp_path / "claims" / "default-owner-repo-9901.json"
        orig_mutate = store.mutate_pending

        def _spy_mutate(mutator_fn, *args, **kwargs):
            claim_doc = json.loads(claim_path.read_text(encoding="utf-8"))
            observed.append(("mutate_pending", claim_doc["status"], claim_doc["runner_name"]))
            return orig_mutate(mutator_fn, *args, **kwargs)

        def _spy_analytics(event, timeout=1.5):
            claim_doc = json.loads(claim_path.read_text(encoding="utf-8"))
            observed.append(("analytics", claim_doc["status"], claim_doc["runner_name"]))

        store.mutate_pending = _spy_mutate
        mock_analytics_cls.return_value.record_event.side_effect = _spy_analytics

        service = WebhookService(pool_store=store)
        res = service.handle_workflow_job(
            {
                "action": "queued",
                "workflow_job": {"id": 9901, "labels": ["gcp-mid"]},
                "repository": {"full_name": "owner/repo"},
            },
            delivery_id="d-order",
        )
        assert res == {"action": "created", "runner_name": "gcp-runner-p1-ordered11112222"}
        assert observed == [
            ("mutate_pending", "spawned", "gcp-runner-p1-ordered11112222"),
            ("analytics", "spawned", "gcp-runner-p1-ordered11112222"),
        ]

    @patch("app.clients.github_client.requests.get")
    @patch("app.services.webhook_service.load_github_apps")
    @patch("app.services.webhook_service.build_github_client")
    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_reconcile_renews_lease_during_slow_delivery_pagination_and_stops_at_deadline(
        self, mock_gh_class, mock_gc_class, mock_build_gh, mock_load_apps, mock_req_get, tmp_path
    ):
        """Slow 23s-per-page delivery pagination renews reconcile lease mid-scan and aborts before 150s deadline."""
        from collections import Counter
        from datetime import datetime, timezone
        from app.clients.github_client import GitHubClient
        from app.services.app_registry import GitHubAppConfig
        from app.services.pool_service import PoolStore

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {"key": "p1", "project_id": "example-p1", "zones": ["us-central1-a"], "weight": 100, "enabled": True}
                ]
            }
        )
        t1 = 1_800_000_000.0
        old_wm = t1 - 600.0
        store.save_pending(
            {
                "inflight_ops": [],
                "queued_retries": [],
                "delivery_watermarks": {"app1": old_wm},
                "last_delivery_check_ts": old_wm,
                "last_full_sweep_ts": t1,
            }
        )
        mock_load_apps.return_value = [
            GitHubAppConfig(key="app1", app_id="1", installation_id="10", private_key="P", webhook_secret="S")
        ]

        mono_val = [1000.0]
        recent_iso = datetime.fromtimestamp(t1 - 40.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")

        def _slow_page_get(*args, **kwargs):
            mono_val[0] += 23.0
            resp = Mock()
            resp.links = {"next": {"url": "https://api.github.com/app/hook/deliveries?cursor=next"}}
            resp.json.return_value = [
                {
                    "id": int(mono_val[0]),
                    "guid": f"g-{mono_val[0]}",
                    "event": "workflow_job",
                    "status_code": 200,
                    "delivered_at": recent_iso,
                }
            ]
            return resp

        mock_req_get.side_effect = _slow_page_get
        real_gh = GitHubClient(app_id="1", installation_id="10", private_key="PEM", app_key="app1")
        real_gh._generate_jwt = Mock(return_value="JWT")
        real_gh.list_runner_jobs_snapshot = Mock(
            return_value={"queued": [], "in_progress_counts": Counter(), "had_errors": False}
        )
        mock_build_gh.return_value = real_gh

        store.renew_reconcile_lease = Mock(wraps=store.renew_reconcile_lease)
        store.release_reconcile_lease = Mock(wraps=store.release_reconcile_lease)
        service = WebhookService(pool_store=store)

        with patch("app.services.webhook_service.time.time", return_value=t1), patch(
            "app.services.webhook_service.time.monotonic", side_effect=lambda: mono_val[0]
        ), patch("app.utils.deadline.time.monotonic", side_effect=lambda: mono_val[0]), patch(
            "app.clients.github_client.datetime"
        ) as mock_dt:
            mock_dt.now.return_value = datetime.fromtimestamp(t1, tz=timezone.utc)
            mock_dt.fromisoformat = datetime.fromisoformat
            service.reconcile_queued_jobs(force_sweep=False, max_duration_seconds=150.0)

        # Must have renewed lease at least twice during slow pagination, aborted before all 10 pages,
        # and released the reconcile lease cleanly on exit.
        assert store.renew_reconcile_lease.call_count >= 2
        assert mock_req_get.call_count < 10
        assert real_gh.last_delivery_aborted is True
        store.release_reconcile_lease.assert_called_once()
        # Aborted scan holds watermark and does NOT trigger a false sweep.
        real_gh.list_runner_jobs_snapshot.assert_not_called()
        pending_after, _ = store.load_pending()
        assert pending_after["delivery_watermarks"]["app1"] == old_wm

    @patch("app.services.webhook_service.load_github_apps")
    @patch("app.services.webhook_service.build_github_client")
    @patch("app.services.webhook_service.GCloudClient")
    @patch("app.services.webhook_service.GitHubClient")
    def test_truncated_fallback_sweep_holds_watermark_when_snapshot_has_per_repo_error(
        self, mock_gh_class, mock_gc_class, mock_build_gh, mock_load_apps, tmp_path
    ):
        """A per-repo 502 (had_errors=True, even with queued=[]) keeps clean=False and holds truncated watermark."""
        from collections import Counter
        from app.services.app_registry import GitHubAppConfig
        from app.services.pool_service import PoolStore

        store = PoolStore(local_path=str(tmp_path))
        store.save_config(
            {
                "pools": [
                    {"key": "p1", "project_id": "example-p1", "zones": ["us-central1-a"], "weight": 100, "enabled": True}
                ]
            }
        )
        t1 = 1_800_000_000.0
        old_wm = t1 - 600.0
        store.save_pending(
            {
                "inflight_ops": [],
                "queued_retries": [],
                "delivery_watermarks": {"app1": old_wm},
                "last_delivery_check_ts": old_wm,
                "last_full_sweep_by_app": {"app1": t1 - 60.0},
            }
        )
        mock_load_apps.return_value = [
            GitHubAppConfig(key="app1", app_id="1", installation_id="10", private_key="P", webhook_secret="S")
        ]
        gh = Mock()
        gh.last_delivery_cutoff = None
        gh.last_delivery_aborted = False
        gh.last_delivery_post_sweep_cutoff = t1 - 20.0
        gh.redeliver_failed_webhooks.return_value = []
        gh.list_runner_jobs_snapshot.return_value = {
            "queued": [],
            "in_progress_counts": Counter(),
            "had_errors": True,
        }
        mock_build_gh.return_value = gh

        service = WebhookService(pool_store=store)
        with patch("app.services.webhook_service.time.time", return_value=t1):
            service.reconcile_queued_jobs()

        gh.list_runner_jobs_snapshot.assert_called_once()
        pending_after, _ = store.load_pending()
        assert pending_after["delivery_watermarks"]["app1"] == old_wm
        assert pending_after["last_full_sweep_by_app"]["app1"] == t1 - 60.0
