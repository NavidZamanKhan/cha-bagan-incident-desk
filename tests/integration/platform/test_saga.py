"""PostgreSQL + SQLite simulated provider + disposable Gitea Saga integration tests."""

from __future__ import annotations

import base64
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from backend.adapters.persistence._postgres import PostgresAuditStore, _connect, _install_schema
from backend.adapters.persistence.authorization import PostgresAuthorization, make_effect_key
from backend.adapters.persistence.saga import PostgresSagaStore
from backend.adapters.remediation.gitops import GiteaGitOpsRemediation, GitOpsConfig
from backend.adapters.remediation.simulated import PersistentSimulatedRemediation
from backend.application.intake import ReplayIntake, project_incident
from backend.application.saga import RemediationSagaCoordinator, SagaActionStep
from backend.contracts import (
    Actor,
    ActorRole,
    AutonomyLevel,
    ClockMode,
    CommandRequest,
    EventType,
    GuardOutcome,
    GuardTrace,
    ReceiptStatus,
    Run,
    RunReading,
    RunStatus,
    SafetySnapshot,
    TimeWindow,
    canonical_payload_digest,
)

_GITEA_URL = os.getenv("CHA_BAGAN_GITEA_URL", "http://127.0.0.1:13000")
_PERMITTED = frozenset({
    "spec.trafficPolicy.connectionPool.tcp.maxConnections",
    "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests",
})
_DR_YAML = (
    "apiVersion: networking.istio.io/v1beta1\n"
    "kind: DestinationRule\n"
    "spec:\n"
    "  host: ledger-service\n"
    "  trafficPolicy:\n"
    "    connectionPool:\n"
    "      tcp:\n"
    "        maxConnections: 20\n"
    "      http:\n"
    "        http1MaxPendingRequests: 10\n"
)


def _pass_guard(_action, _snap, _policy) -> GuardTrace:
    return GuardTrace((), GuardOutcome.PASS)


def _seed_incident(store: PostgresAuditStore) -> tuple[str, str, str]:
    window = TimeWindow("2026-12-03T00:00:00Z", "2026-12-03T00:05:00Z")
    run = Run(f"run-{uuid4()}", "corrected/scenario-A.compact.json", RunReading.CORRECTED,
              "saga-hash", ClockMode.REPLAY, window, window, "fixture", "step11", RunStatus.DEGRADED)
    key = f"saga-intake-{uuid4()}"
    _, incident_id, _ = ReplayIntake(store).start(run, key=key, metric_ids=("MET-A1",))
    return incident_id, run.id, key


def _cleanup_pg(saga_ids: list[str], incident_ids: list[str], intake_keys: list[str], lead: Actor) -> None:
    ledger = PostgresAuthorization()
    ks = ledger.get_kill_state()
    if not ks["kill_enabled"]:
        ledger.kill(lead, True, ks["version"], f"saga-cleanup-{uuid4()}")
    with _connect() as conn, conn.cursor() as cur:
        for sid in saga_ids:
            cur.execute("DELETE FROM platform_audit.sagas WHERE saga_id = %s", (sid,))
        for iid in incident_ids:
            cur.execute("DELETE FROM platform_audit.outbox_executions WHERE incident_id = %s", (iid,))
            cur.execute("DELETE FROM platform_audit.outbox WHERE event_id IN "
                        "(SELECT event_id FROM platform_audit.events WHERE stream_id = %s)", (iid,))
            cur.execute("DELETE FROM platform_audit.refusal_audit WHERE incident_id = %s", (iid,))
            cur.execute("DELETE FROM platform_audit.action_admissions WHERE incident_id = %s", (iid,))
            cur.execute("DELETE FROM platform_audit.safety_decisions WHERE incident_id = %s", (iid,))
            cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s", (iid,))
            cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s", (iid,))
        for key in intake_keys:
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key = 'replay-intake' "
                        "AND idempotency_key = %s", (key,))


def test_postgres_saga_resume_duplicate_ambiguous_reverse_comp_and_no_db_tx_during_io(tmp_path: Path):
    _install_schema()
    lead = Actor("saga-lead", ActorRole.SRE_LEAD)
    audit_store = PostgresAuditStore(project_incident)
    ledger = PostgresAuthorization()
    saga_store = PostgresSagaStore(ledger)
    provider_db = tmp_path / "pg-saga-provider.db"
    provider = PersistentSimulatedRemediation(provider_db)

    saga_ids, inc_ids, keys = [], [], []
    try:
        inc_id, run_id, intake_key = _seed_incident(audit_store)
        inc_ids.append(inc_id)
        keys.append(intake_key)
        ks = ledger.get_kill_state()
        if ks["kill_enabled"]:
            assert ledger.kill(lead, False, ks["version"], f"saga-clear-{uuid4()}").status is ReceiptStatus.APPLIED
        snap = SafetySnapshot(inc_id, 1, "ledger-service", "rev-1", "idle", lead,
                              AutonomyLevel.L2, False, ledger.get_kill_state()["version"],
                              "policy-v1", "2026-12-04T00:00:00Z")

        # Verify ZERO open PostgreSQL transactions on sagas/saga_steps during external execute().
        active_locks_during_io: list[int] = []
        orig_exec = provider.execute

        def checking_exec(cmd, eff_key, fence, ctx):
            with _connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                    "WHERE c.relname IN ('sagas', 'saga_steps') AND l.mode LIKE '%ExclusiveLock%'",
                )
                active_locks_during_io.append(int(cur.fetchone()[0]))
            return orig_exec(cmd, eff_key, fence, ctx)

        provider.execute = checking_exec  # type: ignore[method-assign]

        coord = RemediationSagaCoordinator(
            saga_store, provider,
            kill_state_provider=ledger.get_kill_state,
            evaluate_guards=_pass_guard,
            authoritative_guard=True,
            execution_mode="simulated",
        )

        # 1. Interrupted step + restart recovery (even when kill switch is turned ON after step 0 applied!).
        saga_resume_id = f"saga-resume-{uuid4().hex[:8]}"
        saga_ids.append(saga_resume_id)
        steps_2 = (
            SagaActionStep("step_1", CommandRequest("reserve_action", inc_id, run_id,
                                                    target="svc-1", payload={"target": "svc-1", "n": 1})),
            SagaActionStep("step_2", CommandRequest("reserve_action", inc_id, run_id,
                                                    target="svc-2", payload={"target": "svc-2", "n": 2})),
        )
        digest = canonical_payload_digest([{"name": s.name, "payload": s.command.payload} for s in steps_2])
        eff_0 = make_effect_key(inc_id, digest, f"{saga_resume_id}:step-0:step_1")
        # Simulate crash right after step 0 was admitted AND applied externally to SQLite!
        saga_store.create_or_load_saga(saga_resume_id, inc_id, run_id, digest, "simulated")
        saga_store.prepare_step(saga_resume_id, 0, "step_1", eff_0, fence=1, admit=True)
        orig_exec(steps_2[0].command, eff_0, 1, coord._ctx(saga_resume_id, run_id, "svc-1"))
        assert provider.execution_count(eff_0) == 1

        # Turn ON kill switch -> step 0 MUST reconcile via lookup without re-executing,
        # while step 1 (un-admitted) MUST be blocked by KILL_SWITCH_ENABLED!
        ks2 = ledger.get_kill_state()
        ledger.kill(lead, True, ks2["version"], f"saga-kill-mid-{uuid4()}")
        res_mid = coord.run_simulated_saga(saga_resume_id, inc_id, run_id, lead, steps_2, snapshot=snap)
        assert provider.execution_count(eff_0) == 1  # Reconciled, never re-executed!
        assert res_mid.steps[0].status == "completed"
        assert res_mid.steps[1].status == "failed"
        assert res_mid.saga.failure_reason == "KILL_SWITCH_ENABLED"

        # Clear kill switch and resume -> finishes step 1 cleanly; duplicate delivery is a no-op!
        ks3 = ledger.get_kill_state()
        ledger.kill(lead, False, ks3["version"], f"saga-unclear-{uuid4()}")
        res_done = coord.run_simulated_saga(saga_resume_id, inc_id, run_id, lead, steps_2, snapshot=snap)
        assert res_done.saga.status == "verifying"
        assert all(s.status == "completed" for s in res_done.steps)
        assert active_locks_during_io and all(count == 0 for count in active_locks_during_io)

        # Duplicate delivery does not re-execute either step.
        eff_1 = res_done.steps[1].effect_key
        res_dup = coord.run_simulated_saga(saga_resume_id, inc_id, run_id, lead, steps_2, snapshot=snap)
        assert res_dup.saga.status == "verifying"
        assert provider.execution_count(eff_0) == 1 and provider.execution_count(eff_1) == 1

        # 2. Ambiguous outcome halts without blind retry and escalates.
        saga_amb_id = f"saga-amb-{uuid4().hex[:8]}"
        saga_ids.append(saga_amb_id)
        amb_step = (SagaActionStep("step_amb", CommandRequest("reserve_action", inc_id, run_id,
                                                              target="svc-amb", payload={"target": "svc-amb"})),)
        amb_digest = canonical_payload_digest([{"name": "step_amb", "payload": {"target": "svc-amb"}}])
        eff_amb = make_effect_key(inc_id, amb_digest, f"{saga_amb_id}:step-0:step_amb")
        provider.set_fault(eff_amb, "ambiguous_outcome", remaining=1)
        res_amb = coord.run_simulated_saga(saga_amb_id, inc_id, run_id, lead, amb_step, snapshot=snap)
        assert res_amb.saga.status == "escalated"
        assert res_amb.steps[0].status == "ambiguous"
        assert any(e.event_type is EventType.INCIDENT_ESCALATED for e in audit_store.read(inc_id))

        # 3. Auto reverse-order compensation when step 2 fails transiently before external effect.
        saga_comp_id = f"saga-comp-{uuid4().hex[:8]}"
        saga_ids.append(saga_comp_id)
        comp_steps = (
            SagaActionStep("s1", CommandRequest("reserve_action", inc_id, run_id,
                                                target="svc-1", payload={"target": "svc-1", "c": 1})),
            SagaActionStep("s2", CommandRequest("reserve_action", inc_id, run_id,
                                                target="svc-2", payload={"target": "svc-2", "c": 2})),
        )
        comp_digest = canonical_payload_digest([{"name": s.name, "payload": s.command.payload} for s in comp_steps])
        eff_c2 = make_effect_key(inc_id, comp_digest, f"{saga_comp_id}:step-1:s2")
        provider.set_fault(eff_c2, "transient_pre_effect", remaining=1)
        res_comp = coord.run_simulated_saga(
            saga_comp_id, inc_id, run_id, lead, comp_steps, snapshot=snap,
            auto_compensate_on_failure=True,
        )
        assert res_comp.saga.status == "compensated"
        assert res_comp.steps[0].status == "compensated"
        assert res_comp.steps[1].status == "failed"
    finally:
        _cleanup_pg(saga_ids, inc_ids, keys, lead)


def test_disposable_gitea_gitops_saga_lifecycle_and_compensation_pending_vs_conflict():
    admin_file_env = os.getenv("CHA_BAGAN_GITEA_TOKEN_FILE")
    reviewer_file_env = os.getenv("CHA_BAGAN_GITEA_REVIEWER_TOKEN_FILE")
    if not admin_file_env or not reviewer_file_env:
        pytest.skip("Gitea token files are not configured")
    _install_schema()
    admin_file = Path(admin_file_env)
    reviewer_file = Path(reviewer_file_env)
    admin_headers = {"Authorization": f"token {admin_file.read_text(encoding='utf-8').strip()}"}
    reviewer_headers = {"Authorization": f"token {reviewer_file.read_text(encoding='utf-8').strip()}"}

    lead = Actor("gitops-saga-lead", ActorRole.SRE_LEAD)
    audit_store = PostgresAuditStore(project_incident)
    ledger = PostgresAuthorization()
    saga_store = PostgresSagaStore(ledger)
    saga_ids, inc_ids, keys = [], [], []

    with httpx.Client(base_url=f"{_GITEA_URL}/api/v1", timeout=10.0) as client:
        owner = client.get("/user", headers=admin_headers).json()["login"]
        reviewer = client.get("/user", headers=reviewer_headers).json()["login"]
        repo_name = f"step11-saga-{uuid4().hex[:8]}"
        assert client.post(
            "/user/repos", headers=admin_headers,
            json={"name": repo_name, "auto_init": True, "default_branch": "main", "private": True},
        ).status_code == 201
        repo = f"{owner}/{repo_name}"
        try:
            client.put(f"/repos/{repo}/collaborators/{reviewer}", headers=admin_headers,
                       json={"permission": "write"})
            put_r = client.post(
                f"/repos/{repo}/contents/mesh/dr.yaml", headers=admin_headers,
                json={"branch": "main", "message": "seed dr",
                      "content": base64.b64encode(_DR_YAML.encode()).decode()},
            )
            assert put_r.status_code == 201
            base_sha = str(put_r.json()["commit"]["sha"])
            client.post(
                f"/repos/{repo}/branch_protections", headers=admin_headers,
                json={"branch_name": "main", "enable_push": False, "required_approvals": 1,
                      "enable_status_check": True, "status_check_contexts": ["test/step11-ci"],
                      "block_on_rejected_reviews": True},
            )

            inc_id, run_id, intake_key = _seed_incident(audit_store)
            inc_ids.append(inc_id)
            keys.append(intake_key)
            ks = ledger.get_kill_state()
            if ks["kill_enabled"]:
                ledger.kill(lead, False, ks["version"], f"gitea-saga-clear-{uuid4()}")

            adapter = GiteaGitOpsRemediation(GitOpsConfig(
                base_url=_GITEA_URL, token_file=admin_file,
                allowed_repos=frozenset({repo}), permitted_fields=_PERMITTED,
            ))
            coord = RemediationSagaCoordinator(
                saga_store, adapter,
                kill_state_provider=ledger.get_kill_state,
                evaluate_guards=_pass_guard,
                authoritative_guard=True,
                execution_mode="gitops_test",
            )
            snap = SafetySnapshot(inc_id, 1, repo, base_sha, "idle", lead,
                                  AutonomyLevel.L2, False, ledger.get_kill_state()["version"],
                                  "policy-v1", "2026-12-04T00:00:00Z")
            cmd = CommandRequest("open_revert_pr", inc_id, run_id, target=repo, payload={
                "repo": repo, "file_path": "mesh/dr.yaml", "target_revision": base_sha,
                "changes": {"spec.trafficPolicy.connectionPool.tcp.maxConnections": 200},
            })
            saga_id = f"saga-gitops-{uuid4().hex[:8]}"
            saga_ids.append(saga_id)

            # Pass 1: opens PR and parks honestly in waiting_approval (no self-approval!).
            r1 = coord.run_gitops_saga(
                saga_id, inc_id, run_id, lead, cmd, snapshot=snap,
                required_checks=("test/step11-ci",),
            )
            assert r1.saga.status == "waiting_approval"
            pr_ref = r1.steps[1].provider_ref
            assert pr_ref
            pr_num, head_sha = pr_ref.removeprefix("pr:").split("@", 1)

            # Separate non-admin reviewer approves + passing test status submitted.
            assert client.post(
                f"/repos/{repo}/pulls/{pr_num}/reviews", headers=reviewer_headers,
                json={"event": "APPROVED", "body": "Step 11 non-admin review"},
            ).status_code == 200
            assert client.post(
                f"/repos/{repo}/statuses/{head_sha}", headers=admin_headers,
                json={"state": "success", "context": "test/step11-ci",
                      "description": "TEST STATUS ONLY"},
            ).status_code == 201

            # Pass 2: merges PR; unknown deployment sync cannot prove cause removal.
            r2 = coord.run_gitops_saga(
                saga_id, inc_id, run_id, lead, cmd, snapshot=snap,
                required_checks=("test/step11-ci",),
            )
            assert r2.saga.status == "verifying"
            assert r2.saga.cause_removed is None
            assert r2.saga.deployment_synced is None  # Git merge != cluster deployment sync!
            assert r2.saga.symptom_resolved is None   # No post-fix signal -> held honestly.
            assert r2.saga.failure_reason == "SYNC_UNKNOWN"

            # Post-merge compensation opens compensating PR -> MUST be compensation_pending (NEVER compensated!).
            comp = coord.compensate(saga_id, lead, snapshot=snap, reason="POST_MERGE_ROLLBACK")
            assert comp.saga.status == "compensation_pending"
            assert comp.steps[1].status == "compensation_pending"
        finally:
            client.delete(f"/repos/{repo}", headers=admin_headers)
            _cleanup_pg(saga_ids, inc_ids, keys, lead)
