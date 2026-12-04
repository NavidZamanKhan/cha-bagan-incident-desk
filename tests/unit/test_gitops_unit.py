"""Docker-free unit tests for Step 10 GitOps validation, parsing, circuit breaker, and sync honesty."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest

from backend.adapters.remediation.gitops import (
    CircuitOpenError,
    GiteaGitOpsRemediation,
    GitOpsConfig,
    OutboundTransportError,
    compute_action_digest,
    deterministic_branch_name,
)
from backend.application.worker import OutboxWorker
from backend.contracts import (
    CommandRequest,
    GuardOutcome,
    ReceiptStatus,
    Remediation,
    RunContext,
    Scope,
)

_PERMITTED = frozenset({
    "spec.trafficPolicy.connectionPool.tcp.maxConnections",
    "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests",
})


def _ctx(repo: str = "owner/mesh-config") -> RunContext:
    return RunContext(
        run_id="run-gitops-unit",
        scope=Scope(environment="unit", service=repo),
        as_of="2026-12-04T00:00:00Z",
        config_version="step10",
        adapter_profile="gitops-gitea",
        correlation_id="corr-gitops",
    )


def _make_config(tmp_path: Path, **overrides) -> GitOpsConfig:
    token_file = tmp_path / "token.txt"
    token_file.write_text("unit-test-token", encoding="utf-8")
    defaults = {
        "base_url": "http://127.0.0.1:13000",
        "token_file": token_file,
        "allowed_repos": frozenset({"owner/mesh-config"}),
        "permitted_fields": _PERMITTED,
        "timeout_s": 2.0,
        "max_get_retries": 2,
        "retry_backoff_s": 0.01,
        "circuit_failure_threshold": 2,
        "circuit_cooldown_s": 10.0,
    }
    defaults.update(overrides)
    return GitOpsConfig(**defaults)


def test_adapter_protocol_loopback_guard_and_worker_isolation(tmp_path: Path):
    cfg = _make_config(tmp_path)
    adapter = GiteaGitOpsRemediation(cfg)
    assert isinstance(adapter, Remediation)
    assert adapter.simulated is False
    # OutboxWorker continues to block incident-triggered real remediation in Step 10.
    with pytest.raises(ValueError, match="Real remediation providers remain disabled"):
        OutboxWorker(None, None, adapter)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="loopback"):
        _make_config(tmp_path, base_url="https://gitea.example.com")


def test_validation_rejects_traversal_unauthorized_repo_disallowed_field_and_unsafe_yaml(tmp_path: Path):
    base_sha = "a" * 40
    unsafe_yaml = "spec:\n  bad: !!python/object/apply:os.system ['echo hi']\n"
    dup_json = '{"spec": {"a": 1, "a": 2}}'

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/branches/main"):
            return httpx.Response(200, json={"commit": {"id": base_sha}})
        if "unsafe.yaml" in request.url.path:
            return httpx.Response(200, json={
                "sha": "blob1",
                "content": base64.b64encode(unsafe_yaml.encode()).decode(),
            })
        if "dup.json" in request.url.path:
            return httpx.Response(200, json={
                "sha": "blob2",
                "content": base64.b64encode(dup_json.encode()).decode(),
            })
        return httpx.Response(404)

    adapter = GiteaGitOpsRemediation(_make_config(tmp_path), transport=httpx.MockTransport(handler))
    ctx = _ctx()

    # Unauthorized repo
    res = adapter.preview(CommandRequest("open_revert_pr", "inc-1", "run-1", payload={
        "repo": "evil/repo", "file_path": "mesh/dr.yaml", "target_revision": base_sha,
        "changes": {"spec.trafficPolicy.connectionPool.tcp.maxConnections": 200},
    }), ctx)
    assert res.guards.effective_decision is GuardOutcome.REFUSE
    assert any(g.reason_code == "UNAUTHORIZED_REPO" for g in res.guards.guards)

    # Path traversal
    res = adapter.preview(CommandRequest("open_revert_pr", "inc-1", "run-1", payload={
        "repo": "owner/mesh-config", "file_path": "mesh/../secrets.yaml", "target_revision": base_sha,
        "changes": {"spec.trafficPolicy.connectionPool.tcp.maxConnections": 200},
    }), ctx)
    assert res.guards.effective_decision is GuardOutcome.REFUSE
    assert any(g.reason_code == "INVALID_PATH" for g in res.guards.guards)

    # Disallowed field
    res = adapter.preview(CommandRequest("open_revert_pr", "inc-1", "run-1", payload={
        "repo": "owner/mesh-config", "file_path": "mesh/dr.yaml", "target_revision": base_sha,
        "changes": {"spec.host": "evil-host"},
    }), ctx)
    assert res.guards.effective_decision is GuardOutcome.REFUSE
    assert any(g.reason_code == "UNAUTHORIZED_FIELD" for g in res.guards.guards)

    # Unsafe YAML tag
    res = adapter.preview(CommandRequest("open_revert_pr", "inc-1", "run-1", payload={
        "repo": "owner/mesh-config", "file_path": "mesh/unsafe.yaml", "target_revision": base_sha,
        "changes": {"spec.trafficPolicy.connectionPool.tcp.maxConnections": 200},
    }), ctx)
    assert res.guards.effective_decision is GuardOutcome.REFUSE
    assert any(g.reason_code == "UNSAFE_OR_INVALID_CONFIG" for g in res.guards.guards)

    # Duplicate JSON key
    res = adapter.preview(CommandRequest("open_revert_pr", "inc-1", "run-1", payload={
        "repo": "owner/mesh-config", "file_path": "mesh/dup.json", "target_revision": base_sha,
        "changes": {"spec.trafficPolicy.connectionPool.tcp.maxConnections": 200},
    }), ctx)
    assert res.guards.effective_decision is GuardOutcome.REFUSE
    assert any(g.reason_code == "UNSAFE_OR_INVALID_CONFIG" for g in res.guards.guards)


def test_preview_digest_binding_circuit_breaker_no_blind_post_retry_and_honest_sync(tmp_path: Path):
    base_sha = "b" * 40
    yaml_body = (
        "apiVersion: networking.istio.io/v1beta1\n"
        "kind: DestinationRule\n"
        "spec:\n"
        "  host: ledger-service\n"
        "  trafficPolicy:\n"
        "    connectionPool:\n"
        "      tcp:\n"
        "        maxConnections: 20\n"
        "        connectTimeout: 5s\n"
        "      http:\n"
        "        http1MaxPendingRequests: 10\n"
    )
    post_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_calls
        if request.method == "POST":
            post_calls += 1
            raise httpx.ReadTimeout("simulated post timeout")
        if request.url.path.endswith("/branches/main"):
            return httpx.Response(200, json={"commit": {"id": base_sha}})
        if request.url.path.endswith("/contents/mesh/dr.yaml"):
            return httpx.Response(200, json={
                "sha": "blob-sha-1",
                "content": base64.b64encode(yaml_body.encode()).decode(),
            })
        if request.url.path.endswith("/pulls"):
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    adapter = GiteaGitOpsRemediation(
        _make_config(tmp_path, circuit_failure_threshold=2, max_get_retries=2),
        transport=httpx.MockTransport(handler),
    )
    ctx = _ctx()
    changes = {
        "spec.trafficPolicy.connectionPool.tcp.maxConnections": 200,
        "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests": 1024,
    }
    action_digest = compute_action_digest("owner/mesh-config", "mesh/dr.yaml", base_sha, changes)
    preview = adapter.preview(CommandRequest("open_revert_pr", "inc-1", "run-1", payload={
        "repo": "owner/mesh-config", "file_path": "mesh/dr.yaml",
        "target_revision": base_sha, "changes": changes, "action_digest": action_digest,
    }), ctx)
    assert preview.guards.effective_decision is GuardOutcome.PASS
    assert preview.diff["adapter_validation_only"] is True
    assert preview.diff["authoritative_incident_auth"] is False
    assert preview.diff["before"]["spec.trafficPolicy.connectionPool.tcp.maxConnections"] == 20
    assert preview.diff["after"]["spec.trafficPolicy.connectionPool.tcp.maxConnections"] == 200

    # Wrong approved_preview_digest must fail closed.
    bad_preview = adapter.preview(CommandRequest("open_revert_pr", "inc-1", "run-1", payload={
        "repo": "owner/mesh-config", "file_path": "mesh/dr.yaml",
        "target_revision": base_sha, "changes": changes,
        "approved_preview_digest": "wrong-digest",
    }), ctx)
    assert bad_preview.guards.effective_decision is GuardOutcome.REFUSE
    assert any(g.reason_code == "PREVIEW_MISMATCH" for g in bad_preview.guards.guards)

    # sync_status never invents applied_sha or synced=True.
    sync = adapter.sync_status("owner/mesh-config", base_sha, ctx)
    assert sync.desired_sha == base_sha
    assert sync.applied_sha is None
    assert sync.synced is None
    assert "git_matches_desired=True" in (sync.detail or "")

    # POST timeout must NOT blind-retry (post_calls == 1).
    with pytest.raises(OutboundTransportError):
        adapter.execute(CommandRequest("open_revert_pr", "inc-1", "run-1", payload={
            "repo": "owner/mesh-config", "file_path": "mesh/dr.yaml",
            "target_revision": base_sha, "changes": changes,
            "approved_preview_digest": preview.diff["preview_digest"],
        }), "eff-timeout-1", 1, ctx)
    assert post_calls == 1

    # Second transport failure trips circuit breaker; lookup then fails fast as non-authoritative.
    with pytest.raises(OutboundTransportError):
        adapter._request("POST", "/repos/owner/mesh-config/branches", json_body={})
    with pytest.raises(CircuitOpenError):
        adapter._request("GET", "/repos/owner/mesh-config/branches/main")
    state = adapter.lookup("eff-timeout-1", ctx)
    assert state.status is ReceiptStatus.UNKNOWN
    assert state.detail == "non_authoritative:CircuitOpenError"
    assert deterministic_branch_name("eff-a") != deterministic_branch_name("eff-b")
    assert json.dumps(preview.diff)  # serializable
