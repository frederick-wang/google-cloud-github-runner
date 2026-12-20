import pytest
import logging
from unittest.mock import patch, MagicMock
from app.clients.github_client import GitHubClient


@pytest.fixture
def mock_env_vars(monkeypatch):
    """Set up mock environment variables for GitHub client."""
    monkeypatch.setenv('GITHUB_APP_ID', '12345')
    monkeypatch.setenv('GITHUB_INSTALLATION_ID', '67890')
    monkeypatch.setenv('GITHUB_PRIVATE_KEY_PATH', 'test-key.pem')
    monkeypatch.setenv('GOOGLE_CLOUD_PROJECT', 'test-project')
    monkeypatch.setenv('GITHUB_WEBHOOK_SECRET', 'test-secret')


@pytest.fixture
def mock_private_key_file(tmp_path):
    """Create a temporary private key file."""
    key_file = tmp_path / "test-key.pem"
    key_content = """-----BEGIN RSA PRIVATE KEY-----
MIIEpAIBAAKCAQEA0Z3VS5JJcds3xfn/ygWyF8FqH2XZKbNj8xSNiLnmvlYnxF0s
-----END RSA PRIVATE KEY-----"""
    key_file.write_text(key_content)
    return str(key_file)


class TestGitHubClient:
    def test_init_with_env_vars(self, mock_env_vars):
        """Test GitHubClient initialization with environment variables."""
        client = GitHubClient()

        assert client.app_id == '12345'
        assert client.installation_id == '67890'
        assert client.private_key_path == 'test-key.pem'

    def test_init_missing_config(self):
        """Test GitHubClient initialization with missing configuration."""
        with patch.dict('os.environ', {}, clear=True):
            client = GitHubClient()
            assert client.app_id is None
            assert client.installation_id is None

    @patch('builtins.open', create=True)
    def test_get_private_key_from_file(self, mock_open, mock_env_vars):
        """Test retrieving private key from file."""
        mock_file = MagicMock()
        mock_file.read.return_value = "FAKE_PRIVATE_KEY"
        mock_open.return_value.__enter__.return_value = mock_file

        client = GitHubClient()
        key = client._get_private_key()

        assert key == "FAKE_PRIVATE_KEY"
        mock_open.assert_called_once_with('test-key.pem', 'r')

    def test_get_private_key_from_env_var(self, monkeypatch):
        """Test retrieving private key from environment variable."""
        monkeypatch.setenv('GITHUB_APP_ID', '12345')
        monkeypatch.setenv('GITHUB_INSTALLATION_ID', '67890')
        monkeypatch.setenv('GITHUB_PRIVATE_KEY', 'SECRET_KEY_FROM_ENV')
        monkeypatch.setenv('GOOGLE_CLOUD_PROJECT', 'test-project')
        monkeypatch.setenv('GITHUB_WEBHOOK_SECRET', 'test-secret')

        client = GitHubClient()
        key = client._get_private_key()

        assert key == "SECRET_KEY_FROM_ENV"

    @patch('app.clients.github_client.jwt.encode')
    @patch.object(GitHubClient, '_get_private_key')
    def test_generate_jwt(self, mock_get_key, mock_jwt_encode, mock_env_vars):
        """Test JWT generation."""
        mock_get_key.return_value = "FAKE_KEY"
        mock_jwt_encode.return_value = "FAKE_JWT_TOKEN"

        client = GitHubClient()
        token = client._generate_jwt()

        assert token == "FAKE_JWT_TOKEN"
        mock_jwt_encode.assert_called_once()

    @patch('app.clients.github_client.requests.post')
    @patch.object(GitHubClient, '_generate_jwt')
    def test_get_installation_access_token(self, mock_jwt, mock_post, mock_env_vars):
        """Test getting installation access token."""
        mock_jwt.return_value = "JWT_TOKEN"
        mock_response = MagicMock()
        mock_response.json.return_value = {'token': 'INSTALL_TOKEN'}
        mock_post.return_value = mock_response

        client = GitHubClient()
        token = client.get_installation_access_token()

        assert token == 'INSTALL_TOKEN'
        mock_post.assert_called_once()

    @patch('app.clients.github_client.requests.post')
    @patch.object(GitHubClient, 'get_installation_access_token')
    def test_generate_jit_config_for_repo(self, mock_install_token, mock_post, mock_env_vars):
        """JIT config for a repository uses the repo endpoint and the default group."""
        mock_install_token.return_value = "INSTALL_TOKEN"
        mock_post.return_value.json.return_value = {'encoded_jit_config': 'JIT', 'runner': {'id': 7}}

        client = GitHubClient()
        result = client.generate_jit_config('gcp-runner-abc', ['gcp-ubuntu-24.04'], repo_name='owner/repo')

        assert result == ('JIT', 7)
        args, kwargs = mock_post.call_args
        assert args[0] == 'https://api.github.com/repos/owner/repo/actions/runners/generate-jitconfig'
        assert kwargs['json'] == {
            'name': 'gcp-runner-abc',
            'runner_group_id': 1,
            'labels': ['gcp-ubuntu-24.04'],
            'work_folder': '_work',
        }

    @patch('app.clients.github_client.requests.post')
    @patch.object(GitHubClient, 'get_installation_access_token')
    def test_generate_jit_config_for_org(self, mock_install_token, mock_post, mock_env_vars):
        """JIT config for an organization uses the org endpoint."""
        mock_install_token.return_value = "INSTALL_TOKEN"
        mock_post.return_value.json.return_value = {'encoded_jit_config': 'ORG_JIT', 'runner': {'id': 8}}

        client = GitHubClient()
        result = client.generate_jit_config('gcp-runner-abc', ['gcp-ubuntu-24.04'], org_name='my-org')

        assert result == ('ORG_JIT', 8)
        args, kwargs = mock_post.call_args
        assert args[0] == 'https://api.github.com/orgs/my-org/actions/runners/generate-jitconfig'
        assert kwargs['json']['runner_group_id'] == 1

    @patch('app.clients.github_client.requests.get')
    @patch('app.clients.github_client.requests.post')
    @patch.object(GitHubClient, 'get_installation_access_token')
    def test_generate_jit_config_resolves_runner_group(
        self, mock_install_token, mock_post, mock_get, mock_env_vars, monkeypatch
    ):
        """GITHUB_RUNNER_GROUP is resolved to its ID once and cached."""
        monkeypatch.setenv('GITHUB_RUNNER_GROUP', 'platform-runners')
        mock_install_token.return_value = "INSTALL_TOKEN"
        mock_get.return_value.json.return_value = {
            'runner_groups': [{'id': 1, 'name': 'Default'}, {'id': 5, 'name': 'platform-runners'}]
        }
        mock_post.return_value.json.return_value = {'encoded_jit_config': 'JIT', 'runner': {'id': 9}}

        client = GitHubClient()
        client.generate_jit_config('gcp-runner-a', ['gcp-x'], org_name='my-org')
        client.generate_jit_config('gcp-runner-b', ['gcp-x'], org_name='my-org')

        assert mock_post.call_args.kwargs['json']['runner_group_id'] == 5
        mock_get.assert_called_once()
        assert mock_get.call_args.args[0] == 'https://api.github.com/orgs/my-org/actions/runner-groups'

    @patch('app.clients.github_client.requests.get')
    @patch('app.clients.github_client.requests.post')
    @patch.object(GitHubClient, 'get_installation_access_token')
    def test_generate_jit_config_unknown_runner_group(
        self, mock_install_token, mock_post, mock_get, mock_env_vars, monkeypatch
    ):
        """An unknown runner group fails before any runner is registered."""
        monkeypatch.setenv('GITHUB_RUNNER_GROUP', 'missing')
        mock_install_token.return_value = "INSTALL_TOKEN"
        mock_get.return_value.json.return_value = {'runner_groups': [{'id': 1, 'name': 'Default'}]}

        client = GitHubClient()
        with pytest.raises(ValueError, match="Runner group 'missing' not found"):
            client.generate_jit_config('gcp-runner-a', ['gcp-x'], org_name='my-org')
        mock_post.assert_not_called()

    @patch.object(GitHubClient, 'get_installation_access_token')
    def test_generate_jit_config_no_params(self, mock_install_token, mock_env_vars):
        """Test that ValueError is raised when neither org nor repo is provided."""
        mock_install_token.return_value = "FAKE_TOKEN"
        client = GitHubClient()

        with pytest.raises(ValueError, match="Either org_name or repo_name must be provided"):
            client.generate_jit_config('gcp-runner-a', ['gcp-x'])

    @patch('app.clients.github_client.requests.delete')
    @patch.object(GitHubClient, 'get_installation_access_token')
    def test_delete_runner(self, mock_install_token, mock_delete, mock_env_vars):
        """Test deleting a runner registration by ID."""
        mock_install_token.return_value = "INSTALL_TOKEN"

        client = GitHubClient()
        client.delete_runner(7, org_name='my-org')

        assert mock_delete.call_args.args[0] == 'https://api.github.com/orgs/my-org/actions/runners/7'

    def test_get_private_key_no_source(self):
        """Test that ValueError is raised when no private key source is configured."""
        with patch.dict('os.environ', {'GITHUB_APP_ID': '12345', 'GITHUB_INSTALLATION_ID': '67890'}, clear=True):
            client = GitHubClient()
            with pytest.raises(ValueError, match="No private key source configured"):
                client._get_private_key()

    @patch.object(GitHubClient, '_get_private_key')
    @patch('app.clients.github_client.jwt.encode')
    def test_generate_jwt_error(self, mock_jwt, mock_get_key, mock_env_vars):
        """Test JWT generation error handling."""
        mock_get_key.side_effect = Exception("Key error")

        client = GitHubClient()
        with pytest.raises(Exception, match="Key error"):
            client._generate_jwt()


class TestGitHubClientDeliveryIdLogging:
    """Tests to verify that delivery_id is logged in GitHubClient methods."""

    @patch("app.clients.github_client.requests.post")
    @patch.object(GitHubClient, "get_installation_access_token")
    def test_jit_config_for_repo_logs_delivery_id(
        self, mock_install_token, mock_post, mock_env_vars, caplog
    ):
        """Test that delivery_id is logged when generating a JIT config for a repo."""
        mock_install_token.return_value = "INSTALL_TOKEN"
        mock_response = MagicMock()
        mock_response.json.return_value = {"encoded_jit_config": "JIT", "runner": {"id": 1}}
        mock_post.return_value = mock_response

        client = GitHubClient()

        with caplog.at_level(logging.INFO, logger="app.clients.github_client"):
            client.generate_jit_config(
                "gcp-runner-a", ["gcp-x"], repo_name="owner/repo", delivery_id="gh-repo-delivery-001"
            )

        assert any(
            "gh-repo-delivery-001" in r.message for r in caplog.records
        ), "delivery_id not found in log for repo JIT config"

    @patch("app.clients.github_client.requests.post")
    @patch.object(GitHubClient, "get_installation_access_token")
    def test_jit_config_for_org_logs_delivery_id(
        self, mock_install_token, mock_post, mock_env_vars, caplog
    ):
        """Test that delivery_id is logged when generating a JIT config for an org."""
        mock_install_token.return_value = "INSTALL_TOKEN"
        mock_response = MagicMock()
        mock_response.json.return_value = {"encoded_jit_config": "JIT", "runner": {"id": 1}}
        mock_post.return_value = mock_response

        client = GitHubClient()

        with caplog.at_level(logging.INFO, logger="app.clients.github_client"):
            client.generate_jit_config(
                "gcp-runner-a", ["gcp-x"], org_name="my-org", delivery_id="gh-org-delivery-001"
            )

        assert any(
            "gh-org-delivery-001" in r.message for r in caplog.records
        ), "delivery_id not found in log for org JIT config"


class TestGitHubClientEnhancements:
    """Tests for token caching, dependabot/in-progress snapshot, and webhook redelivery."""

    @patch("app.clients.github_client.requests.post")
    @patch.object(GitHubClient, "_generate_jwt", return_value="JWT_TOKEN")
    def test_installation_token_is_cached_until_near_expiry(self, mock_jwt, mock_post, mock_env_vars):
        from datetime import datetime, timedelta, timezone

        future = (datetime.now(timezone.utc) + timedelta(minutes=50)).isoformat().replace("+00:00", "Z")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"token": "CACHED_TOKEN", "expires_at": future}
        mock_post.return_value = mock_resp

        client1 = GitHubClient()
        client2 = GitHubClient()
        assert client1.get_installation_access_token() == "CACHED_TOKEN"
        assert client2.get_installation_access_token() == "CACHED_TOKEN"
        mock_post.assert_called_once()

    @patch("app.clients.github_client.requests.get")
    @patch.object(GitHubClient, "get_installation_access_token", return_value="TOK")
    def test_list_runner_jobs_snapshot_counts_in_progress_and_dependabot(self, mock_tok, mock_get, mock_env_vars):
        repos_resp = MagicMock()
        repos_resp.json.return_value = {
            "repositories": [{"full_name": "org/repo", "owner": {"login": "org", "type": "Organization"}}]
        }
        queued_runs = MagicMock()
        queued_runs.json.return_value = {"workflow_runs": [{"id": 10}]}
        in_prog_runs = MagicMock()
        in_prog_runs.json.return_value = {"workflow_runs": [{"id": 11}]}
        jobs_10 = MagicMock()
        jobs_10.json.return_value = {
            "jobs": [
                {"id": 100, "status": "queued", "labels": ["Dependabot"], "created_at": "2020-01-01T00:00:00Z"},
                {
                    "id": 101,
                    "run_id": 10,
                    "status": "queued",
                    "labels": ["gcp-mid"],
                    "html_url": "https://github.com/org/repo/actions/runs/10/job/101",
                    "created_at": "2020-01-01T00:00:00Z",
                },
            ]
        }
        jobs_11 = MagicMock()
        jobs_11.json.return_value = {
            "jobs": [
                {"id": 102, "status": "in_progress", "labels": ["gcp-mid"], "created_at": "2020-01-01T00:00:00Z"},
            ]
        }
        mock_get.side_effect = [repos_resp, queued_runs, jobs_10, in_prog_runs, jobs_11]

        client = GitHubClient()
        snapshot = client.list_runner_jobs_snapshot()

        assert [j["template"] for j in snapshot["queued"]] == ["dependabot", "gcp-mid"]
        assert snapshot["queued"][1]["run_id"] == 10
        assert snapshot["queued"][1]["job_url"] == "https://github.com/org/repo/actions/runs/10/job/101"
        assert snapshot["in_progress_counts"] == {"gcp-mid": 1}

    @patch("app.clients.github_client.requests.get")
    @patch.object(GitHubClient, "get_installation_access_token", return_value="TOK")
    def test_list_runner_jobs_snapshot_raises_on_rate_limit(self, mock_tok, mock_get, mock_env_vars):
        import requests as req

        repos_resp = MagicMock()
        repos_resp.json.return_value = {
            "repositories": [{"full_name": "org/repo", "owner": {"login": "org", "type": "Organization"}}]
        }
        rate_resp = MagicMock()
        rate_resp.status_code = 429
        rate_resp.raise_for_status.side_effect = req.HTTPError("429 Too Many Requests", response=rate_resp)
        mock_get.side_effect = [repos_resp, rate_resp]

        client = GitHubClient()
        with pytest.raises(req.HTTPError):
            client.list_runner_jobs_snapshot()

    @patch("app.clients.github_client.requests.post")
    @patch("app.clients.github_client.requests.get")
    @patch.object(GitHubClient, "_generate_jwt", return_value="JWT_TOKEN")
    def test_redeliver_failed_webhooks(self, mock_jwt, mock_get, mock_post, mock_env_vars):
        from datetime import datetime, timedelta, timezone

        now_dt = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
        now_ts = now_dt.timestamp()
        old_failed = (now_dt - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
        fresh_failed = (now_dt - timedelta(seconds=5)).isoformat().replace("+00:00", "Z")

        mock_get.return_value.links = {}
        mock_get.return_value.json.return_value = [
            {
                "id": 1,
                "guid": "g-1",
                "event": "workflow_job",
                "status_code": 502,
                "redelivery": False,
                "delivered_at": old_failed,
            },
            {
                "id": 2,
                "guid": "g-2",
                "event": "workflow_job",
                "status_code": 200,
                "redelivery": False,
                "delivered_at": old_failed,
            },
            {
                "id": 3,
                "guid": "g-3",
                "event": "workflow_job",
                "status_code": 500,
                "redelivery": True,
                "delivered_at": old_failed,
            },
            {
                "id": 4,
                "guid": "g-4",
                "event": "workflow_job",
                "status_code": 504,
                "redelivery": False,
                "delivered_at": fresh_failed,
            },
            {
                "id": 5,
                "guid": "g-5",
                "event": "workflow_job",
                "status_code": None,
                "redelivery": False,
                "delivered_at": old_failed,
            },
            {
                "id": 6,
                "guid": "g-6",
                "event": "workflow_job",
                "status_code": 0,
                "redelivery": False,
                "delivered_at": old_failed,
            },
        ]

        attempted = set()
        since = now_ts - 300.0
        client = GitHubClient()
        redelivered = client.redeliver_failed_webhooks(since, attempted, now=now_ts)

        # Must fetch per_page=100 without status=failure so 0/None timeouts are included.
        assert mock_get.call_args.kwargs["params"] == {"per_page": 100}
        assert "status" not in mock_get.call_args.kwargs["params"]
        assert client.last_delivery_cutoff == now_ts - 20.0
        assert redelivered == [1, 3, 5, 6]
        assert {1, 3, 5, 6}.issubset(attempted)
        assert 4 not in attempted
        assert mock_post.call_count == 4

    @patch("app.clients.github_client.requests.post")
    @patch("app.clients.github_client.requests.get")
    @patch.object(GitHubClient, "_generate_jwt", return_value="JWT_TOKEN")
    def test_redeliver_paginates_link_cursor_isolates_post_errors_and_caps_redelivery_retries(
        self, mock_jwt, mock_get, mock_post, mock_env_vars
    ):
        from datetime import datetime, timedelta, timezone
        import requests as req

        now_dt = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
        now_ts = now_dt.timestamp()
        t_5s = (now_dt - timedelta(seconds=5)).isoformat().replace("+00:00", "Z")
        t_40s = (now_dt - timedelta(seconds=40)).isoformat().replace("+00:00", "Z")
        t_80s = (now_dt - timedelta(seconds=80)).isoformat().replace("+00:00", "Z")
        t_400s = (now_dt - timedelta(seconds=400)).isoformat().replace("+00:00", "Z")

        # Newer 2xx delivery (even > cutoff) suppresses retrying older failure with same guid;
        # page 1 -> page 2 cursor pagination stops when t_400s < since.
        page1 = MagicMock()
        page1.links = {"next": {"url": "https://api.github.com/app/hook/deliveries?cursor=abc&per_page=100"}}
        page1.json.return_value = [
            {
                "id": 9,
                "guid": "guid-recovered",
                "event": "workflow_job",
                "status_code": 200,
                "redelivery": True,
                "delivered_at": t_5s,
            },
            {
                "id": 10,
                "guid": "guid-cap",
                "event": "workflow_job",
                "status_code": 502,
                "redelivery": False,
                "delivered_at": t_40s,
            },
            {
                "id": 11,
                "guid": "guid-post-fail",
                "event": "workflow_job",
                "status_code": 500,
                "redelivery": False,
                "delivered_at": t_40s,
            },
        ]
        page2 = MagicMock()
        page2.links = {"next": {"url": "https://api.github.com/app/hook/deliveries?cursor=should-not-fetch"}}
        page2.json.return_value = [
            {
                "id": 12,
                "guid": "guid-recovered",
                "event": "workflow_job",
                "status_code": 500,
                "redelivery": False,
                "delivered_at": t_80s,
            },
            {
                "id": 13,
                "guid": "guid-cap",
                "event": "workflow_job",
                "status_code": 502,
                "redelivery": False,
                "delivered_at": t_80s,
            },
            {
                "id": 14,
                "guid": "guid-4xx",
                "event": "workflow_job",
                "status_code": 400,
                "redelivery": False,
                "delivered_at": t_80s,
            },
            {
                "id": 15,
                "guid": "guid-too-old",
                "event": "workflow_job",
                "status_code": 500,
                "redelivery": False,
                "delivered_at": t_400s,
            },
        ]
        mock_get.side_effect = [page1, page2]

        def _post_side_effect(url, **kwargs):
            if url.endswith("/11/attempts"):
                raise req.ConnectionError("transient network drop")
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            return resp

        mock_post.side_effect = _post_side_effect

        client = GitHubClient()
        guid_counts = {}
        redelivered_t1 = client.redeliver_failed_webhooks(now_ts - 300.0, now=now_ts, guid_attempts=guid_counts)

        # Followed cursor to page 2 and stopped once t_400s < since (never fetched page 3).
        assert mock_get.call_count == 2
        assert mock_get.call_args_list[0].kwargs["params"] == {"per_page": 100}
        assert mock_get.call_args_list[1].args[0].endswith("cursor=abc&per_page=100")
        assert mock_get.call_args_list[1].kwargs["params"] is None
        # ID 12 skipped because newer 2xx (id=9) exists; ID 13 skipped (max 1 retry/guid/tick);
        # ID 11 POST error did not abort ID 14 (4xx).
        assert redelivered_t1 == [10, 14]
        assert guid_counts["guid-cap"] == 1
        # ID 11 at t_40s failed transiently -> last_delivery_cutoff clamped to t_40s instead of t_20s.
        assert client.last_delivery_cutoff == now_ts - 40.0

        # Cross-tick retry of failed redelivery=True up to MAX_REDELIVERY_ATTEMPTS=2, even after cache clear!
        GitHubClient.clear_caches()
        tick2_page = MagicMock()
        tick2_page.links = {}
        tick2_page.json.return_value = [
            {
                "id": 20,
                "guid": "guid-cap",
                "event": "workflow_job",
                "status_code": 503,
                "redelivery": True,
                "delivered_at": t_40s,
            }
        ]
        mock_get.side_effect = [tick2_page]
        redelivered_t2 = client.redeliver_failed_webhooks(now_ts - 300.0, now=now_ts, guid_attempts=guid_counts)
        assert redelivered_t2 == [20]
        assert guid_counts["guid-cap"] == 2

        # Tick 3 (after cold start): guid-cap hit cap=2 in persisted guid_counts -> never loops again.
        GitHubClient.clear_caches()
        tick3_page = MagicMock()
        tick3_page.links = {}
        tick3_page.json.return_value = [
            {
                "id": 21,
                "guid": "guid-cap",
                "event": "workflow_job",
                "status_code": 503,
                "redelivery": True,
                "delivered_at": t_40s,
            }
        ]
        mock_get.side_effect = [tick3_page]
        redelivered_t3 = client.redeliver_failed_webhooks(now_ts - 300.0, now=now_ts, guid_attempts=guid_counts)
        assert redelivered_t3 == []

        # Rate-limit (429) on POST /attempts must re-raise instead of silently advancing watermark.
        err_resp = MagicMock()
        err_resp.status_code = 429
        http_err = req.HTTPError("429 Too Many Requests", response=err_resp)
        mock_post.side_effect = http_err
        rate_page = MagicMock()
        rate_page.links = {}
        rate_page.json.return_value = [
            {
                "id": 99,
                "guid": "guid-rate",
                "event": "workflow_job",
                "status_code": 500,
                "redelivery": False,
                "delivered_at": t_40s,
            }
        ]
        mock_get.side_effect = [rate_page]
        with pytest.raises(req.HTTPError):
            client.redeliver_failed_webhooks(now_ts - 300.0, now=now_ts)
        assert client.last_delivery_cutoff is None

    @patch("app.clients.github_client.requests.post")
    @patch("app.clients.github_client.requests.get")
    @patch.object(GitHubClient, "_generate_jwt", return_value="JWT_TOKEN")
    def test_redeliver_stops_pagination_on_2xx_and_non_workflow_job_older_than_since(
        self, mock_jwt, mock_get, mock_post, mock_env_vars, caplog
    ):
        """Page 1 stops pagination immediately when older 2xx or non-workflow_job deliveries pass since."""
        from datetime import datetime, timedelta, timezone
        import logging

        now_dt = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
        now_ts = now_dt.timestamp()
        t_40s = (now_dt - timedelta(seconds=40)).isoformat().replace("+00:00", "Z")
        t_400s = (now_dt - timedelta(seconds=400)).isoformat().replace("+00:00", "Z")

        page1 = MagicMock()
        page1.links = {"next": {"url": "https://api.github.com/app/hook/deliveries?cursor=page2&per_page=100"}}
        page1.json.return_value = [
            {
                "id": 101,
                "guid": "g-ok-recent",
                "event": "workflow_job",
                "status_code": 200,
                "redelivery": False,
                "delivered_at": t_40s,
            },
            {
                "id": 102,
                "guid": "g-ok-old",
                "event": "workflow_job",
                "status_code": 200,
                "redelivery": False,
                "delivered_at": t_400s,
            },
            {
                "id": 103,
                "guid": "g-push-old",
                "event": "push",
                "status_code": 200,
                "redelivery": False,
                "delivered_at": t_400s,
            },
        ]
        mock_get.return_value = page1

        client = GitHubClient()
        with caplog.at_level(logging.WARNING, logger="app.clients.github_client"):
            redelivered = client.redeliver_failed_webhooks(now_ts - 300.0, now=now_ts)

        assert redelivered == []
        assert mock_get.call_count == 1
        mock_post.assert_not_called()
        assert not any("MAX_DELIVERY_PAGES" in r.message for r in caplog.records)

    @patch("app.clients.github_client.requests.post")
    @patch("app.clients.github_client.requests.get")
    @patch.object(GitHubClient, "_generate_jwt", return_value="JWT_TOKEN")
    def test_redeliver_clamps_cutoff_on_5xx_ignores_404_and_returns_none_on_truncation(
        self, mock_jwt, mock_get, mock_post, mock_env_vars, caplog
    ):
        """Transient 5xx clamps last_delivery_cutoff; permanent 404 does not; MAX_DELIVERY_PAGES sets None."""
        from datetime import datetime, timedelta, timezone
        import logging
        import requests as req
        from app.clients.github_client import MAX_DELIVERY_PAGES

        now_dt = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
        now_ts = now_dt.timestamp()
        t_40s = (now_dt - timedelta(seconds=40)).isoformat().replace("+00:00", "Z")
        t_100s = (now_dt - timedelta(seconds=100)).isoformat().replace("+00:00", "Z")

        # Case 1: Transient 502 on delivery at t_100s clamps cutoff to now_ts - 100s.
        page_502 = MagicMock()
        page_502.links = {}
        page_502.json.return_value = [
            {
                "id": 201,
                "guid": "g-ok",
                "event": "workflow_job",
                "status_code": 500,
                "delivered_at": t_40s,
            },
            {
                "id": 202,
                "guid": "g-502",
                "event": "workflow_job",
                "status_code": 500,
                "delivered_at": t_100s,
            },
        ]
        mock_get.return_value = page_502

        def _post_502(url, **kwargs):
            if url.endswith("/202/attempts"):
                resp = MagicMock()
                resp.status_code = 502
                raise req.HTTPError("502 Bad Gateway", response=resp)
            ok = MagicMock()
            ok.raise_for_status.return_value = None
            return ok

        mock_post.side_effect = _post_502
        client = GitHubClient()
        res_502 = client.redeliver_failed_webhooks(now_ts - 300.0, now=now_ts)
        assert res_502 == [201]
        assert client.last_delivery_cutoff == now_ts - 100.0
        assert client.last_delivery_truncated is False

        # Ancient (>30m) persistent 500 is bounded by MAX_DELIVERY_HOLD_SECONDS (1800s) so it never pins forever.
        GitHubClient.clear_caches()
        t_3600s = (now_dt - timedelta(seconds=3600)).isoformat().replace("+00:00", "Z")
        page_old_500 = MagicMock()
        page_old_500.links = {}
        page_old_500.json.return_value = [
            {
                "id": 2020,
                "guid": "g-old-500",
                "event": "workflow_job",
                "status_code": 500,
                "delivered_at": t_3600s,
            }
        ]
        mock_get.return_value = page_old_500
        resp_500 = MagicMock()
        resp_500.status_code = 500
        mock_post.side_effect = req.HTTPError("500 Internal Server Error", response=resp_500)
        client.redeliver_failed_webhooks(now_ts - 4000.0, now=now_ts)
        assert client.last_delivery_cutoff == now_ts - 1800.0

        # Case 2: Permanent 404 on /attempts does NOT hold cutoff back forever.
        GitHubClient.clear_caches()
        page_404 = MagicMock()
        page_404.links = {}
        page_404.json.return_value = [
            {
                "id": 203,
                "guid": "g-404",
                "event": "workflow_job",
                "status_code": 500,
                "delivered_at": t_100s,
            }
        ]
        mock_get.return_value = page_404
        resp_404 = MagicMock()
        resp_404.status_code = 404
        mock_post.side_effect = req.HTTPError("404 Not Found", response=resp_404)
        res_404 = client.redeliver_failed_webhooks(now_ts - 300.0, now=now_ts)
        assert res_404 == []
        assert client.last_delivery_cutoff == now_ts - 20.0

        # Case 3: Pagination hitting MAX_DELIVERY_PAGES with remaining next cursor sets last_delivery_cutoff=None.
        GitHubClient.clear_caches()
        trunc_pages = []
        for idx in range(MAX_DELIVERY_PAGES):
            p = MagicMock()
            p.links = {"next": {"url": f"https://api.github.com/app/hook/deliveries?cursor=p{idx + 2}"}}
            p.json.return_value = [
                {
                    "id": 300 + idx,
                    "guid": f"g-trunc-{idx}",
                    "event": "workflow_job",
                    "status_code": 200,
                    "delivered_at": t_40s,
                }
            ]
            trunc_pages.append(p)
        mock_get.side_effect = trunc_pages
        mock_post.side_effect = None
        with caplog.at_level(logging.WARNING, logger="app.clients.github_client"):
            res_trunc = client.redeliver_failed_webhooks(now_ts - 300.0, now=now_ts)
        assert res_trunc == []
        assert client.last_delivery_cutoff is None
        assert client.last_delivery_truncated is True
        assert client.last_delivery_post_sweep_cutoff == now_ts - 20.0
        assert any("holding delivery watermark" in r.message for r in caplog.records)

    @patch("app.clients.github_client.requests.get")
    @patch.object(GitHubClient, "_generate_jwt", return_value="JWT_TOKEN")
    @patch.object(GitHubClient, "get_installation_access_token", return_value="TOK")
    def test_pagination_respects_should_continue_and_snapshot_reports_per_repo_502(
        self, mock_tok, mock_jwt, mock_get, mock_env_vars
    ):
        """Delivery pagination aborts via should_continue; snapshot marks had_errors=True on per-repo 502."""
        from datetime import datetime, timedelta, timezone
        import requests as req

        now_dt = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
        now_ts = now_dt.timestamp()
        t_40s = (now_dt - timedelta(seconds=40)).isoformat().replace("+00:00", "Z")

        # Delivery pagination stops before page 3 when should_continue flips False.
        page = MagicMock()
        page.links = {"next": {"url": "https://api.github.com/app/hook/deliveries?cursor=next"}}
        page.json.return_value = [
            {"id": 501, "guid": "g1", "event": "workflow_job", "status_code": 200, "delivered_at": t_40s}
        ]
        mock_get.return_value = page
        calls = [0]

        def _continue_two_pages():
            calls[0] += 1
            return calls[0] <= 2

        client = GitHubClient()
        client.redeliver_failed_webhooks(now_ts - 300.0, now=now_ts, should_continue=_continue_two_pages)
        assert mock_get.call_count == 2
        assert client.last_delivery_aborted is True
        assert client.last_delivery_cutoff is None
        assert client.last_delivery_truncated is False

        # Snapshot marks had_errors=True when repo B returns 502 while repo A succeeds empty.
        repos_resp = MagicMock()
        repos_resp.json.return_value = {
            "repositories": [
                {"full_name": "org/repo-ok", "owner": {"login": "org", "type": "Organization"}},
                {"full_name": "org/repo-502", "owner": {"login": "org", "type": "Organization"}},
            ]
        }
        empty_runs = MagicMock()
        empty_runs.json.return_value = {"workflow_runs": []}
        err_502 = MagicMock()
        err_502.status_code = 502
        fail_resp = MagicMock()
        fail_resp.raise_for_status.side_effect = req.HTTPError("502 Bad Gateway", response=err_502)

        mock_get.side_effect = [repos_resp, empty_runs, empty_runs, fail_resp]
        snap = client.list_runner_jobs_snapshot()
        assert snap["queued"] == []
        assert snap["had_errors"] is True

        # should_continue returning False aborts list_runner_jobs_snapshot and marks had_errors=True.
        mock_get.reset_mock()
        mock_get.side_effect = None
        snap_aborted = client.list_runner_jobs_snapshot(should_continue=lambda: False)
        assert snap_aborted["queued"] == []
        assert snap_aborted["had_errors"] is True
        mock_get.assert_not_called()
