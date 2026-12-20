import random
from unittest.mock import MagicMock, patch

import pytest

from app.clients.gcloud_client import GCloudClient
from app.services.pool_service import (
    PoolConfig,
    PoolStore,
    PoolStoreConflictError,
    get_cooldown_remaining,
    parse_runner_pool_key,
    select_targets,
    set_cooldown,
)


class TestPoolConfigAndParsing:
    def test_pool_validation(self):
        pool = PoolConfig(key="poola", project_id="example-proj-a", zones=["asia-east2-a", "asia-east2-b"], weight=70)
        pool.validate()
        assert pool.region == "asia-east2"

        with pytest.raises(ValueError, match="Invalid pool key"):
            PoolConfig(key="dependabot", project_id="example-proj-a", zones=["asia-east2-a"]).validate()

        with pytest.raises(ValueError, match="same region"):
            PoolConfig(key="poola", project_id="example-proj-a", zones=["asia-east2-a", "us-central1-a"]).validate()

        with pytest.raises(ValueError, match="weight"):
            PoolConfig(key="poola", project_id="example-proj-a", zones=["asia-east2-a"], weight=-1).validate()

    def test_parse_runner_pool_key(self):
        assert parse_runner_pool_key("gcp-runner-poola-0123456789abcdef") == "poola"
        assert parse_runner_pool_key("gcp-runner-dependabot-poolb-0123456789abcdef") == "poolb"
        assert parse_runner_pool_key("gcp-runner-0123456789abcdef") is None
        assert parse_runner_pool_key("gcp-runner-dependabot-0123456789abcdef") is None
        assert parse_runner_pool_key("other-runner-123") is None


class TestWeightedSelectionAndCooldowns:
    def test_weighted_distribution_and_standby_ordering(self):
        pools = [
            PoolConfig(key="p1", project_id="example-proj-1", zones=["asia-east2-a"], weight=80, enabled=True),
            PoolConfig(key="p2", project_id="example-proj-2", zones=["asia-east2-a"], weight=20, enabled=True),
            PoolConfig(key="bak", project_id="example-proj-3", zones=["asia-east2-a"], weight=0, enabled=True),
            PoolConfig(key="off", project_id="example-proj-4", zones=["asia-east2-a"], weight=100, enabled=False),
        ]
        rng = random.Random(42)
        first_hits = {"p1": 0, "p2": 0}
        for _ in range(500):
            targets = select_targets(pools, "gcp-mid", rng=rng)
            keys = [p.key for p, _ in targets]
            assert keys[-1] == "bak"
            assert "off" not in keys
            first_hits[keys[0]] += 1

        # Expect roughly 80/20 split with generous tolerance.
        assert 350 <= first_hits["p1"] <= 450
        assert 50 <= first_hits["p2"] <= 150

    def test_zone_and_project_cooldowns_and_template_filter(self):
        pools = [
            PoolConfig(
                key="p1",
                project_id="example-proj-1",
                zones=["asia-east2-a", "asia-east2-b"],
                weight=50,
                allowed_templates=["gcp-slim", "gcp-mid"],
            ),
            PoolConfig(key="p2", project_id="example-proj-2", zones=["asia-east2-a"], weight=50),
        ]
        # Template filter excludes p1 for gcp-std.
        targets_std = select_targets(pools, "gcp-std")
        assert [(p.key, z) for p, z in targets_std] == [("p2", "asia-east2-a")]

        # Zone stockout skips only asia-east2-a on p1, keeping asia-east2-b available.
        set_cooldown("example-proj-1", zone="asia-east2-a", seconds=60, reason="stockout")
        rem, reason = get_cooldown_remaining("example-proj-1", zone="asia-east2-a")
        assert rem > 0 and reason == "stockout"
        targets_mid = select_targets(pools, "gcp-mid")
        assert ("p1", "asia-east2-a") not in [(p.key, z) for p, z in targets_mid]
        assert ("p1", "asia-east2-b") in [(p.key, z) for p, z in targets_mid]

        # Project-wide quota cooldown removes all zones of example-proj-1.
        set_cooldown("example-proj-1", zone=None, seconds=60, reason="quota")
        targets_after_quota = select_targets(pools, "gcp-mid")
        assert [(p.key, z) for p, z in targets_after_quota] == [("p2", "asia-east2-a")]

    def test_wildcard_allowed_templates_matches_all(self):
        wildcard_pool = PoolConfig(
            key="p1",
            project_id="example-proj-1",
            zones=["asia-east2-a"],
            weight=50,
            allowed_templates=["*"],
        )
        assert wildcard_pool.allows_template("gcp-slim") is True
        assert wildcard_pool.allows_template("gcp-std") is True
        assert [(p.key, z) for p, z in select_targets([wildcard_pool], "gcp-std")] == [("p1", "asia-east2-a")]

        normalized = PoolConfig.from_dict({
            "key": "p1",
            "project_id": "example-proj-1",
            "zones": ["asia-east2-a"],
            "allowed_templates": ["*", "gcp-slim"],
        })
        assert normalized.allowed_templates == []
        assert normalized.allows_template("gcp-mid") is True


class TestPoolStore:
    def test_local_store_roundtrip_and_safe_archival(self, tmp_path):
        store = PoolStore(local_path=str(tmp_path))
        assert store.is_persistent is True

        doc = {
            "analytics_firestore_enabled": False,
            "pools": [
                {"key": "p1", "project_id": "example-proj-1", "zones": ["asia-east2-a"], "weight": 60, "enabled": True},
                {"key": "p2", "project_id": "example-proj-2", "zones": ["asia-east2-b"], "weight": 40, "enabled": True},
            ],
        }
        gen = store.save_config(doc)
        loaded, loaded_gen = store.load_config()
        assert loaded_gen == gen
        assert len(loaded["pools"]) == 2

        # Archiving while VMs active keeps pool in registry with enabled=False, archived=True.
        assert store.remove_or_archive_pool("p2", active_vm_count=2) == "archived"
        p2 = store.get_pool("p2", bypass_cache=True)
        assert p2 is not None and p2.archived is True and p2.enabled is False

        # Removing with 0 active VMs removes it completely.
        assert store.remove_or_archive_pool("p2", active_vm_count=0) == "removed"
        assert store.get_pool("p2", bypass_cache=True) is None

    def test_gcs_store_optimistic_lock_retry(self):
        store = PoolStore(bucket="example-config-bucket")
        session = MagicMock()

        def _resp(code, data):
            r = MagicMock()
            r.status_code = code
            r.json.return_value = data
            r.text = str(data)
            return r

        # First mutate attempt hits 412 conflict; second succeeds with fresh generation.
        session.request.side_effect = [
            _resp(200, {"generation": "1"}),
            _resp(200, {"inflight_ops": [], "queued_retries": []}),
            _resp(412, {"error": {"message": "Precondition Failed"}}),
            _resp(200, {"generation": "2"}),
            _resp(200, {"inflight_ops": [], "queued_retries": []}),
            _resp(200, {"generation": "3"}),
        ]

        with patch.object(GCloudClient, "_get_session", return_value=session):
            store.mutate_pending(lambda d: d["queued_retries"].append({"job_id": 99}))

        assert session.request.call_count == 6
        last_call = session.request.call_args_list[-1]
        assert last_call.kwargs["params"]["ifGenerationMatch"] == "2"

        # Exhausting retries raises PoolStoreConflictError.
        session.request.side_effect = [
            _resp(200, {"generation": "3"}),
            _resp(200, {"inflight_ops": [], "queued_retries": []}),
            _resp(412, {}),
        ]
        with patch.object(GCloudClient, "_get_session", return_value=session):
            with pytest.raises(PoolStoreConflictError):
                store.mutate_pending(lambda d: None, max_attempts=1)

    def test_gcs_read_pins_generation_and_logs_429_rate_limit(self, caplog):
        """Media GET pins the metadata generation and 429 writes log a rate-limit warning."""
        import logging

        store = PoolStore(bucket="cfg-bucket", local_path="")
        session = MagicMock()

        def _resp(code, data):
            r = MagicMock()
            r.status_code = code
            r.json.return_value = data
            r.text = str(data)
            return r

        session.request.side_effect = [
            _resp(200, {"generation": "42"}),
            _resp(200, {"inflight_ops": [], "queued_retries": []}),
            _resp(429, {"error": {"message": "Too Many Requests"}}),
        ]
        with patch.object(GCloudClient, "_get_session", return_value=session):
            doc, gen = store.load_pending()
            assert gen == "42"
            assert doc["inflight_ops"] == []
            media_call = session.request.call_args_list[1]
            assert media_call.kwargs["params"] == {"alt": "media", "generation": "42"}

            with caplog.at_level(logging.WARNING, logger="app.services.pool_service"):
                with pytest.raises(RuntimeError, match="429"):
                    store.save_pending(doc, expected_generation="42")

        assert any("rate-limited (429)" in r.message for r in caplog.records)

        # Pinned-generation media 404 raises PoolStoreConflictError rather than returning empty doc.
        session.request.side_effect = [
            _resp(200, {"generation": "99"}),
            _resp(404, {}),
        ]
        with patch.object(GCloudClient, "_get_session", return_value=session):
            with pytest.raises(PoolStoreConflictError):
                store.load_pending()

    def test_remove_pool_requires_archive_first_and_draining_pending(self, tmp_path):
        """Active pools archive on first removal even with 0 VMs; hard-delete needs archived+drained."""
        store = PoolStore(bucket="", local_path=str(tmp_path))
        store.save_config(
            {
                "analytics_firestore_enabled": False,
                "pools": [
                    {"key": "p1", "project_id": "example-proj-1", "zones": ["asia-east2-a"], "weight": 100, "enabled": True}
                ],
            }
        )

        # First remove on an active pool with 0 VMs archives it rather than hard-deleting immediately.
        assert store.remove_or_archive_pool("p1", active_vm_count=0, has_pending=False) == "archived"
        p1 = store.get_pool("p1", bypass_cache=True)
        assert p1 is not None and p1.archived is True and p1.enabled is False

        # While pending ops still reference the archived pool, second remove keeps it archived.
        assert store.remove_or_archive_pool("p1", active_vm_count=0, has_pending=True) == "archived"
        assert store.get_pool("p1", bypass_cache=True) is not None

        # Once already archived with 0 VMs and no pending ops, removal hard-deletes it.
        assert store.remove_or_archive_pool("p1", active_vm_count=0, has_pending=False) == "removed"
        assert store.get_pool("p1", bypass_cache=True) is None

    def test_reconcile_lease_excludes_concurrent_instance_recovers_after_ttl_and_spares_pending(self, tmp_path):
        """reconcile_lease.json enforces cross-instance mutual exclusion, TTL recovery, and never touches pending.json."""
        store = PoolStore(bucket="", local_path=str(tmp_path))
        pending_gen_before = store.save_pending({"inflight_ops": [{"op_name": "op-keep"}], "queued_retries": []})

        t0 = 1_800_000_000.0
        ok_a, gen_a = store.try_acquire_reconcile_lease("inst-a", ttl_seconds=150.0, now=t0)
        assert ok_a is True and gen_a is not None
        assert (tmp_path / "reconcile_lease.json").is_file()

        # Second instance is rejected while TTL is active.
        ok_b, gen_b = store.try_acquire_reconcile_lease("inst-b", ttl_seconds=150.0, now=t0 + 60.0)
        assert ok_b is False and gen_b is None

        # After TTL expires (e.g. inst-a crashed without releasing), inst-b takes over cleanly.
        ok_b2, gen_b2 = store.try_acquire_reconcile_lease("inst-b", ttl_seconds=150.0, now=t0 + 151.0)
        assert ok_b2 is True and gen_b2 is not None
        assert gen_b2 != gen_a

        # Stale release from inst-a with old generation does not clobber inst-b's lease.
        store.release_reconcile_lease("inst-a", expected_generation=gen_a)
        ok_c, _ = store.try_acquire_reconcile_lease("inst-c", ttl_seconds=150.0, now=t0 + 160.0)
        assert ok_c is False

        # Proper release by inst-b allows inst-c immediately.
        store.release_reconcile_lease("inst-b", expected_generation=gen_b2)
        ok_c2, _ = store.try_acquire_reconcile_lease("inst-c", ttl_seconds=150.0, now=t0 + 161.0)
        assert ok_c2 is True

        # pending.json was never modified by any lease acquisition/release.
        pending_after, pending_gen_after = store.load_pending()
        assert pending_gen_after == pending_gen_before
        assert pending_after["inflight_ops"] == [{"op_name": "op-keep"}]

    def test_gcs_reconcile_lease_412_race_returns_false(self):
        """Concurrent GCS ifGenerationMatch 412 race returns (False, None) cleanly."""
        store = PoolStore(bucket="cfg-bucket", local_path="")
        session = MagicMock()

        def _resp(code, data):
            r = MagicMock()
            r.status_code = code
            r.json.return_value = data
            r.text = str(data)
            return r

        session.request.side_effect = [
            _resp(404, {}),
            _resp(412, {"error": {"message": "Precondition Failed"}}),
        ]
        with patch.object(GCloudClient, "_get_session", return_value=session):
            ok, gen = store.try_acquire_reconcile_lease("inst-loser", ttl_seconds=150.0, now=1_800_000_000.0)
        assert ok is False and gen is None

    def test_renew_reconcile_lease_extends_ttl_and_detects_conflict(self, tmp_path):
        """renew_reconcile_lease bumps generation, extends TTL, and returns (False, None) on conflict."""
        store = PoolStore(bucket="", local_path=str(tmp_path))
        t0 = 1_800_000_000.0
        ok, gen1 = store.try_acquire_reconcile_lease("inst-a", ttl_seconds=120.0, now=t0)
        assert ok is True and gen1 is not None

        # Renew at t0 + 60s extends expiry to t0 + 180s.
        renewed, gen2 = store.renew_reconcile_lease("inst-a", expected_generation=gen1, ttl_seconds=120.0, now=t0 + 60.0)
        assert renewed is True and gen2 is not None and gen2 != gen1

        # Peer cannot take over at t0 + 150s because renewal extended expiry past t0 + 120s.
        ok_peer, _ = store.try_acquire_reconcile_lease("inst-b", ttl_seconds=120.0, now=t0 + 150.0)
        assert ok_peer is False

        # Stale generation renewal fails cleanly.
        stale_ok, stale_gen = store.renew_reconcile_lease("inst-a", expected_generation=gen1, ttl_seconds=120.0, now=t0 + 70.0)
        assert stale_ok is False and stale_gen is None

        # GCS 412 conflict on renewal returns (False, None).
        gcs_store = PoolStore(bucket="cfg-bucket", local_path="")
        session = MagicMock()
        r_412 = MagicMock()
        r_412.status_code = 412
        r_412.text = "Precondition Failed"
        session.request.return_value = r_412
        with patch.object(GCloudClient, "_get_session", return_value=session):
            ok_gcs, gen_gcs = gcs_store.renew_reconcile_lease("inst-a", expected_generation="7", now=t0)
        assert ok_gcs is False and gen_gcs is None

    def test_job_claims_enforce_cas_dedupe_finalize_release_expiry_and_gcs_412(self, tmp_path):
        """Per-job claims under claims/ isolate from pending.json, dedupe across instances, and honor TTL/release."""
        store = PoolStore(bucket="", local_path=str(tmp_path))
        pending_gen_before = store.save_pending({"inflight_ops": [], "queued_retries": []})
        t0 = 1_800_000_000.0

        ok1, gen1, runner1 = store.try_acquire_job_claim("personal", "owner/repo", 42, ttl_seconds=90.0, now=t0)
        assert ok1 is True and gen1 is not None and runner1 is None
        assert (tmp_path / "claims" / "personal-owner-repo-42.json").is_file()

        # Concurrent container is rejected while claim is active.
        ok2, gen2, runner2 = store.try_acquire_job_claim("personal", "owner/repo", 42, ttl_seconds=90.0, now=t0 + 10.0)
        assert ok2 is False and gen2 is None and runner2 is None

        # Finalize records spawned runner name and extends TTL.
        store.finalize_job_claim(
            "personal",
            "owner/repo",
            42,
            "gcp-runner-p1-aaaabbbbccccdddd",
            expected_generation=gen1,
            ttl_seconds=1800.0,
            now=t0 + 12.0,
        )
        ok3, gen3, runner3 = store.try_acquire_job_claim("personal", "owner/repo", 42, ttl_seconds=90.0, now=t0 + 200.0)
        assert ok3 is False and gen3 is None and runner3 == "gcp-runner-p1-aaaabbbbccccdddd"

        # Mismatched expected_runner_name does NOT release the claim.
        store.release_job_claim("personal", "owner/repo", 42, expected_runner_name="gcp-runner-other", now=t0 + 201.0)
        ok4, _, runner4 = store.try_acquire_job_claim("personal", "owner/repo", 42, ttl_seconds=90.0, now=t0 + 202.0)
        assert ok4 is False and runner4 == "gcp-runner-p1-aaaabbbbccccdddd"

        # Matching expected_runner_name releases so retry acquires immediately.
        store.release_job_claim(
            "personal",
            "owner/repo",
            42,
            expected_runner_name="gcp-runner-p1-aaaabbbbccccdddd",
            now=t0 + 203.0,
        )
        ok5, gen5, _ = store.try_acquire_job_claim("personal", "owner/repo", 42, ttl_seconds=90.0, now=t0 + 204.0)
        assert ok5 is True and gen5 is not None

        # After TTL expires without release (e.g. container crash), takeover succeeds cleanly.
        ok6, gen6, _ = store.try_acquire_job_claim("personal", "owner/repo", 42, ttl_seconds=90.0, now=t0 + 300.0)
        assert ok6 is True and gen6 is not None and gen6 != gen5

        # Release by expected_generation frees immediately; pending.json untouched.
        store.release_job_claim("personal", "owner/repo", 42, expected_generation=gen6, now=t0 + 301.0)
        ok7, _, _ = store.try_acquire_job_claim("personal", "owner/repo", 42, ttl_seconds=90.0, now=t0 + 302.0)
        assert ok7 is True
        _, pending_gen_after = store.load_pending()
        assert pending_gen_after == pending_gen_before

        # GCS fast path uses 1 POST with ifGenerationMatch=0; on 412 reads existing spawned runner.
        gcs_store = PoolStore(bucket="cfg-bucket", local_path="")
        session = MagicMock()

        def _resp(code, data):
            r = MagicMock()
            r.status_code = code
            r.json.return_value = data
            r.text = str(data)
            return r

        session.request.side_effect = [
            _resp(412, {"error": {"message": "Precondition Failed"}}),
            _resp(200, {"generation": "11"}),
            _resp(200, {"status": "spawned", "runner_name": "gcp-runner-p1-peer", "expires_at": t0 + 1800.0}),
        ]
        with patch.object(GCloudClient, "_get_session", return_value=session):
            ok_g, gen_g, runner_g = gcs_store.try_acquire_job_claim("personal", "owner/repo", 42, now=t0)
        assert ok_g is False and gen_g is None and runner_g == "gcp-runner-p1-peer"
        assert session.request.call_args_list[0].kwargs["params"]["ifGenerationMatch"] == "0"
        assert session.request.call_args_list[0].kwargs["params"]["name"] == "claims/personal-owner-repo-42.json"

    def test_finalize_job_claim_retries_transient_gcs_429_and_succeeds(self):
        """finalize_job_claim retries transient GCS 429 before giving up so spawned claims persist."""
        gcs_store = PoolStore(bucket="cfg-bucket", local_path="")
        session = MagicMock()

        def _resp(code, data):
            r = MagicMock()
            r.status_code = code
            r.json.return_value = data
            r.text = str(data)
            return r

        session.request.side_effect = [
            _resp(429, {"error": {"message": "Rate Limit Exceeded"}}),
            _resp(200, {"generation": "22"}),
        ]
        with patch.object(GCloudClient, "_get_session", return_value=session), patch(
            "app.services.pool_service.time.sleep"
        ) as mock_sleep:
            gcs_store.finalize_job_claim(
                "personal",
                "owner/repo",
                42,
                "gcp-runner-p1-retryok",
                expected_generation="21",
                ttl_seconds=1800.0,
                now=1_800_000_000.0,
            )

        assert session.request.call_count == 2
        mock_sleep.assert_called_once()
        assert 0.45 <= mock_sleep.call_args.args[0] <= 0.56
        assert session.request.call_args_list[1].kwargs["params"]["ifGenerationMatch"] == "21"

        # 412 conflict, requests.Timeout, and permanent 403 all stop immediately with zero sleep retries.
        import requests as req

        for side_effect in (
            [_resp(412, {"error": {"message": "Precondition Failed"}})],
            req.ReadTimeout("timed out"),
            [_resp(403, {"error": {"message": "Forbidden"}})],
        ):
            session.request.reset_mock()
            session.request.side_effect = side_effect
            with patch.object(GCloudClient, "_get_session", return_value=session), patch(
                "app.services.pool_service.time.sleep"
            ) as mock_sleep_stop:
                gcs_store.finalize_job_claim(
                    "personal", "owner/repo", 42, "gcp-runner-p1-stop", expected_generation="21", now=1_800_000_000.0
                )
            assert session.request.call_count == 1
            mock_sleep_stop.assert_not_called()
