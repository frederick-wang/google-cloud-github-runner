"""
GitHub Client for authenticating and interacting with the GitHub API.
"""
import os
import time
import jwt
import requests
import logging

REQUEST_TIMEOUT = 30  # seconds
DEFAULT_RUNNER_GROUP_ID = 1  # GitHub's built-in "Default" runner group

logger = logging.getLogger(__name__)


class GitHubClient:
    """Client for authenticated interactions with the GitHub API as a GitHub App."""

    def __init__(self):
        """Initialize GitHubClient with environment configuration."""
        self.app_id = os.environ.get('GITHUB_APP_ID')
        self.installation_id = os.environ.get('GITHUB_INSTALLATION_ID')
        self.private_key = os.environ.get('GITHUB_PRIVATE_KEY')
        self.private_key_path = os.environ.get('GITHUB_PRIVATE_KEY_PATH')
        self.project_id = os.environ.get('GOOGLE_CLOUD_PROJECT')
        self.runner_group = os.environ.get('GITHUB_RUNNER_GROUP', '').strip()
        self._runner_group_ids = {}

        if not all([self.app_id, self.installation_id]) or not (self.private_key_path or self.private_key):
            logger.warning("GitHub App configuration missing.")

    def _get_private_key(self):
        """
        Retrieve the GitHub App private key.

        Returns:
            str: The private key content.

        Raises:
            ValueError: If no private key source is configured.
        """
        # Retrun environment variable
        if self.private_key:
            return self.private_key
        # Return file content
        elif self.private_key_path:
            with open(self.private_key_path, 'r') as f:
                return f.read()
        else:
            raise ValueError("No private key source configured.")

    def _generate_jwt(self):
        """Generates a JWT for GitHub App authentication."""
        try:
            private_key = self._get_private_key()

            payload = {
                'iat': int(time.time()),
                'exp': int(time.time()) + (10 * 60),
                'iss': self.app_id
            }

            encoded_jwt = jwt.encode(payload, private_key, algorithm='RS256')
            return encoded_jwt
        except Exception as e:
            logger.error(f"Error generating JWT: {e}")
            raise

    def get_installation_access_token(self):
        """Obtains an installation access token."""
        # https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app
        jwt_token = self._generate_jwt()
        headers = {
            'Authorization': f'Bearer {jwt_token}',
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28'
        }
        url = f'https://api.github.com/app/installations/{self.installation_id}/access_tokens'

        response = requests.post(url, headers=headers, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        # The installation access token will expire after 1 hour.
        return response.json()['token']

    def _api_headers(self):
        """Return headers authenticated with an installation access token."""
        return {
            'Authorization': f'Bearer {self.get_installation_access_token()}',
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28'
        }

    @staticmethod
    def _actions_url(org_name=None, repo_name=None):
        """Return the Actions API base URL for an organization or repository."""
        if org_name:
            return f"https://api.github.com/orgs/{org_name}/actions"
        if repo_name:
            return f"https://api.github.com/repos/{repo_name}/actions"
        raise ValueError("Either org_name or repo_name must be provided")

    def _get_runner_group_id(self, org_name, headers):
        """Resolve GITHUB_RUNNER_GROUP to its ID (cached); falls back to the default group."""
        if not self.runner_group:
            return DEFAULT_RUNNER_GROUP_ID
        if not org_name:
            logger.warning("Runner groups only exist for organizations; using the default group.")
            return DEFAULT_RUNNER_GROUP_ID
        cache_key = (org_name, self.runner_group)
        if cache_key in self._runner_group_ids:
            return self._runner_group_ids[cache_key]

        # https://docs.github.com/en/rest/actions/self-hosted-runner-groups#list-self-hosted-runner-groups-for-an-organization
        url = f"https://api.github.com/orgs/{org_name}/actions/runner-groups"
        page = 1
        while True:
            response = requests.get(
                url, headers=headers, params={'per_page': 100, 'page': page}, timeout=REQUEST_TIMEOUT
            )
            response.raise_for_status()
            groups = response.json().get('runner_groups', [])
            for group in groups:
                if group.get('name') == self.runner_group:
                    self._runner_group_ids[cache_key] = group['id']
                    return group['id']
            if len(groups) < 100:
                break
            page += 1
        raise ValueError(f"Runner group '{self.runner_group}' not found in organization {org_name}")

    def generate_jit_config(self, runner_name, labels, org_name=None, repo_name=None, delivery_id=None):
        """Create a single-use JIT runner config; returns (encoded_jit_config, runner_id)."""
        # https://docs.github.com/en/rest/actions/self-hosted-runners#create-configuration-for-a-just-in-time-runner-for-an-organization
        headers = self._api_headers()
        url = f"{self._actions_url(org_name, repo_name)}/runners/generate-jitconfig"
        body = {
            'name': runner_name,
            'runner_group_id': self._get_runner_group_id(org_name, headers),
            'labels': labels,
            'work_folder': '_work',
        }
        logger.info(
            "Create JIT config for runner %s in %s, delivery_id: %s",
            runner_name,
            org_name or repo_name,
            delivery_id,
        )
        response = requests.post(url, headers=headers, json=body, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        data = response.json()
        return data['encoded_jit_config'], data['runner']['id']

    def list_installation_repositories(self, headers=None):
        """Return the installation's repositories as {'name', 'org'} dicts."""
        headers = headers or self._api_headers()
        repos = []
        page = 1
        while True:
            response = requests.get(
                'https://api.github.com/installation/repositories',
                headers=headers,
                params={'per_page': 100, 'page': page},
                timeout=REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            repositories = response.json().get('repositories', [])
            for item in repositories:
                owner = item.get('owner') or {}
                repos.append({
                    'name': item['full_name'],
                    'org': owner.get('login') if owner.get('type') == 'Organization' else None,
                })
            if len(repositories) < 100:
                return repos
            page += 1

    def list_queued_gcp_jobs(self):
        """Return queued workflow jobs carrying a gcp-* label across the installation."""
        headers = self._api_headers()
        jobs = []
        seen_runs = set()
        for repo in self.list_installation_repositories(headers=headers):
            try:
                for run_status in ('queued', 'in_progress'):
                    page = 1
                    while True:
                        response = requests.get(
                            f"https://api.github.com/repos/{repo['name']}/actions/runs",
                            headers=headers,
                            params={'status': run_status, 'per_page': 100, 'page': page},
                            timeout=REQUEST_TIMEOUT,
                        )
                        response.raise_for_status()
                        runs = response.json().get('workflow_runs', [])
                        for run in runs:
                            if run['id'] in seen_runs:
                                continue
                            seen_runs.add(run['id'])
                            jobs_page = 1
                            while True:
                                jobs_response = requests.get(
                                    f"https://api.github.com/repos/{repo['name']}/actions/runs/{run['id']}/jobs",
                                    headers=headers,
                                    params={'per_page': 100, 'page': jobs_page},
                                    timeout=REQUEST_TIMEOUT,
                                )
                                jobs_response.raise_for_status()
                                run_jobs = jobs_response.json().get('jobs', [])
                                for job in run_jobs:
                                    labels = job.get('labels', [])
                                    if job.get('status') == 'queued' and any(
                                        label.startswith('gcp-') for label in labels
                                    ):
                                        jobs.append({
                                            'repo': repo['name'],
                                            'org': repo['org'],
                                            'job_id': job.get('id'),
                                            'labels': labels,
                                            'created_at': job.get('created_at'),
                                        })
                                if len(run_jobs) < 100:
                                    break
                                jobs_page += 1
                        if len(runs) < 100:
                            break
                        page += 1
            except requests.RequestException as e:
                logger.warning("Failed to scan %s: %s", repo['name'], e)
        return jobs

    def delete_runner(self, runner_id, org_name=None, repo_name=None, delivery_id=None):
        """Delete a registered runner by ID."""
        # https://docs.github.com/en/rest/actions/self-hosted-runners#delete-a-self-hosted-runner-from-an-organization
        url = f"{self._actions_url(org_name, repo_name)}/runners/{runner_id}"
        logger.info("Delete runner %s, delivery_id: %s", runner_id, delivery_id)
        response = requests.delete(url, headers=self._api_headers(), timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
