"""Live disposable-repo Gitea integration tests for Step 10 GitOps remediation adapter."""

from __future__ import annotations

import base64
import os
import time
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import yaml

from backend.adapters.remediation.gitops import (
    AUTHORITATIVE_NOT_FOUND,
    GiteaGitOpsRemediation,
    GitOpsConfig,
    compute_action_digest,
    deterministic_branch_name,
)
from backend.contracts import (
    CommandRequest,
    EffectReceipt,
    GuardOutcome,
    ReceiptStatus,
    RunContext,
    Scope,
)

_GITEA_URL = os.getenv("CHA_BAGAN_GITEA_URL", "http://127.0.0.1:13000")
_PERMITTED = frozenset({
    "spec.trafficPolicy.connectionPool.tcp.maxConnections",
    "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests",
})
_INITIAL_DR_YAML = (
    "apiVersion: networking.istio.io/v1beta1\n"
    "kind: DestinationRule\n"
    "metadata:\n"
    "  name: ledger-service\n"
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


def _secret_path(env_var: str) -> Path:
    val = os.getenv(env_var)
    if not val:
        pytest.skip(f"{env_var} is not set")
    return Path(val)


def _create_disposable_repo(
    client: httpx.Client,
    admin_headers: dict[str, str],
    owner: str,
    reviewer: str,
) -> tuple[str, str, str]:
    repo_name = f"step10-gitops-{uuid4().hex[:8]}"
    created = client.post(
        "/user/repos",
        headers=admin_headers,
        json={"name": repo_name, "auto_init": True, "default_branch": "main", "private": True},
    )
    assert created.status_code == 201, created.text
    full_repo = f"{owner}/{repo_name}"
    collab = client.put(
        f"/repos/{full_repo}/collaborators/{reviewer}",
        headers=admin_headers,
        json={"permission": "write"},
    )
    assert collab.status_code in (200, 204), collab.text

    put_file = client.post(
        f"/repos/{full_repo}/contents/mesh/destination-rule.yaml",
        headers=admin_headers,
        json={
            "branch": "main",
            "content": base64.b64encode(_INITIAL_DR_YAML.encode("utf-8")).decode("ascii"),
            "message": "chore: seed broken destination rule",
        },
    )
    assert put_file.status_code == 201, put_file.text
    head_sha = str(put_file.json()["commit"]["sha"])
    blob_sha = str(put_file.json()["content"]["sha"])
    return full_repo, head_sha, blob_sha


def _ctx(repo: str) -> RunContext:
    return RunContext(
        run_id=f"run-{uuid4().hex[:8]}",
        scope=Scope(environment="gitea-disposable", service=repo),
        as_of="2026-12-04T00:00:00Z",
        config_version="step10",
        adapter_profile="gitops-gitea",
        correlation_id=f"corr-{uuid4().hex[:8]}",
    )


def test_gitops_preview_execute_duplicate_gated_merge_and_honest_sync():
    admin_token_file = _secret_path("CHA_BAGAN_GITEA_TOKEN_FILE")
    reviewer_token_file = _secret_path("CHA_BAGAN_GITEA_REVIEWER_TOKEN_FILE")
    admin_headers = {"Authorization": f"token {admin_token_file.read_text(encoding='utf-8').strip()}"}
    reviewer_headers = {"Authorization": f"token {reviewer_token_file.read_text(encoding='utf-8').strip()}"}

    with httpx.Client(base_url=f"{_GITEA_URL}/api/v1", timeout=10.0) as client:
        owner = client.get("/user", headers=admin_headers).json()["login"]
        reviewer = client.get("/user", headers=reviewer_headers).json()["login"]
        repo, base_sha, _ = _create_disposable_repo(client, admin_headers, owner, reviewer)
        try:
            prot = client.post(
                f"/repos/{repo}/branch_protections",
                headers=admin_headers,
                json={
                    "branch_name": "main",
                    "enable_push": False,
                    "required_approvals": 1,
                    "enable_status_check": True,
                    "status_check_contexts": ["test/step10-check"],
                    "block_on_rejected_reviews": True,
                },
            )
            assert prot.status_code == 201, prot.text

            adapter = GiteaGitOpsRemediation(GitOpsConfig(
                base_url=_GITEA_URL,
                token_file=admin_token_file,
                allowed_repos=frozenset({repo}),
                permitted_fields=_PERMITTED,
            ))
            ctx = _ctx(repo)
            changes = {
                "spec.trafficPolicy.connectionPool.tcp.maxConnections": 200,
                "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests": 1024,
            }
            action_digest = compute_action_digest(repo, "mesh/destination-rule.yaml", base_sha, changes)
            cmd = CommandRequest("open_revert_pr", "inc-a", ctx.run_id, target=repo, payload={
                "repo": repo,
                "file_path": "mesh/destination-rule.yaml",
                "target_revision": base_sha,
                "changes": changes,
                "action_digest": action_digest,
            })
            preview = adapter.preview(cmd, ctx)
            assert preview.guards.effective_decision is GuardOutcome.PASS
            assert preview.diff["before"]["spec.trafficPolicy.connectionPool.tcp.maxConnections"] == 20
            assert preview.diff["after"]["spec.trafficPolicy.connectionPool.tcp.maxConnections"] == 200

            bound_cmd = CommandRequest("open_revert_pr", "inc-a", ctx.run_id, target=repo, payload={
                **cmd.payload,
                "approved_preview_digest": preview.diff["preview_digest"],
            })
            effect_key = f"eff-step10-{uuid4().hex}"
            assert adapter.lookup(effect_key, ctx).detail == AUTHORITATIVE_NOT_FOUND

            # Execute opens PR; duplicate execute returns exact same PR with zero duplicates.
            r1 = adapter.execute(bound_cmd, effect_key, 1, ctx)
            assert r1.status is ReceiptStatus.PENDING and r1.provider_ref
            r2 = adapter.execute(bound_cmd, effect_key, 2, ctx)
            assert r2.status is ReceiptStatus.PENDING and r2.provider_ref == r1.provider_ref
            prs = client.get(f"/repos/{repo}/pulls", headers=admin_headers, params={"state": "all"}).json()
            assert len(prs) == 1
            pr_num = prs[0]["number"]
            head_sha = prs[0]["head"]["sha"]

            # Merge refused with missing approval and missing check.
            m_no_gate = adapter.merge_if_approved(
                repo, pr_num, expected_head_sha=head_sha, expected_base_sha=base_sha,
                required_checks=("test/step10-check",), effect_key=effect_key,
            )
            assert m_no_gate.status is ReceiptStatus.REFUSED

            # Failed check blocks merge even after reviewer approves.
            client.post(
                f"/repos/{repo}/statuses/{head_sha}", headers=admin_headers,
                json={"state": "failure", "context": "test/step10-check",
                      "description": "TEST STATUS: simulated failure"},
            )
            client.post(
                f"/repos/{repo}/pulls/{pr_num}/reviews", headers=reviewer_headers,
                json={"event": "APPROVED", "body": "Non-admin approval"},
            )
            m_failed_ci = adapter.merge_if_approved(
                repo, pr_num, expected_head_sha=head_sha, expected_base_sha=base_sha,
                required_checks=("test/step10-check",), effect_key=effect_key,
            )
            assert m_failed_ci.status is ReceiptStatus.REFUSED

            # Passing test status + existing non-admin approval permits gated merge.
            client.post(
                f"/repos/{repo}/statuses/{head_sha}", headers=admin_headers,
                json={"state": "success", "context": "test/step10-check",
                      "description": "TEST STATUS ONLY (not real CI execution)"},
            )
            merged = adapter.merge_if_approved(
                repo, pr_num, expected_head_sha=head_sha, expected_base_sha=base_sha,
                required_checks=("test/step10-check",), effect_key=effect_key,
            )
            assert merged.status is ReceiptStatus.APPLIED and merged.provider_ref
            merge_sha = merged.provider_ref.split("@", 1)[1]

            # Lookup now reports APPLIED; sync_status reports Git head != deployment sync.
            state = adapter.lookup(effect_key, ctx)
            assert state.status is ReceiptStatus.APPLIED and state.provider_ref == merged.provider_ref
            sync = adapter.sync_status(repo, merge_sha, ctx)
            assert sync.desired_sha == merge_sha
            assert sync.applied_sha is None and sync.synced is None
            assert "git_matches_desired=True" in (sync.detail or "")

            # Verify unrelated field `connectTimeout: 5s` remained completely untouched.
            file_after = client.get(
                f"/repos/{repo}/contents/mesh/destination-rule.yaml",
                headers=admin_headers, params={"ref": merge_sha},
            ).json()
            parsed_after = yaml.safe_load(base64.b64decode(file_after["content"]).decode("utf-8"))
            assert parsed_after["spec"]["trafficPolicy"]["connectionPool"]["tcp"]["connectTimeout"] == "5s"
            assert parsed_after["spec"]["trafficPolicy"]["connectionPool"]["tcp"]["maxConnections"] == 200
            assert parsed_after["spec"]["trafficPolicy"]["connectionPool"]["http"]["http1MaxPendingRequests"] == 1024
        finally:
            client.delete(f"/repos/{repo}", headers=admin_headers)


def test_gitops_partial_execution_recovery_stale_revision_and_branch_ownership():
    admin_token_file = _secret_path("CHA_BAGAN_GITEA_TOKEN_FILE")
    reviewer_token_file = _secret_path("CHA_BAGAN_GITEA_REVIEWER_TOKEN_FILE")
    admin_headers = {"Authorization": f"token {admin_token_file.read_text(encoding='utf-8').strip()}"}
    reviewer_headers = {"Authorization": f"token {reviewer_token_file.read_text(encoding='utf-8').strip()}"}

    with httpx.Client(base_url=f"{_GITEA_URL}/api/v1", timeout=10.0) as client:
        owner = client.get("/user", headers=admin_headers).json()["login"]
        reviewer = client.get("/user", headers=reviewer_headers).json()["login"]
        repo, base_sha, blob_sha = _create_disposable_repo(client, admin_headers, owner, reviewer)
        try:
            adapter = GiteaGitOpsRemediation(GitOpsConfig(
                base_url=_GITEA_URL,
                token_file=admin_token_file,
                allowed_repos=frozenset({repo}),
                permitted_fields=_PERMITTED,
            ))
            ctx = _ctx(repo)
            changes = {"spec.trafficPolicy.connectionPool.tcp.maxConnections": 200}

            # 1. Stale target_revision refused without mutating repo.
            stale = adapter.execute(CommandRequest("open_revert_pr", "inc-s", ctx.run_id, payload={
                "repo": repo, "file_path": "mesh/destination-rule.yaml",
                "target_revision": "0" * 40, "changes": changes,
            }), f"eff-stale-{uuid4().hex}", 1, ctx)
            assert stale.status is ReceiptStatus.REFUSED

            # 2. Partial Case A: branch exists at base_sha, commit missing -> recovers cleanly.
            eff_a = f"eff-partial-branch-{uuid4().hex}"
            br_a = deterministic_branch_name(eff_a)
            assert client.post(
                f"/repos/{repo}/branches", headers=admin_headers,
                json={"new_branch_name": br_a, "old_ref_name": base_sha},
            ).status_code == 201
            assert adapter.lookup(eff_a, ctx).detail == "authoritative:branch_without_commit"
            cmd = CommandRequest("open_revert_pr", "inc-a", ctx.run_id, payload={
                "repo": repo, "file_path": "mesh/destination-rule.yaml",
                "target_revision": base_sha, "changes": changes,
            })
            rec_a = adapter.execute(cmd, eff_a, 2, ctx)
            assert rec_a.status is ReceiptStatus.PENDING and rec_a.provider_ref
            assert adapter.lookup(eff_a, ctx).detail == "authoritative:pr_open"

            # 3. Partial Case B: commit exists with exact Effect-Key, PR missing -> opens PR without 2nd commit.
            eff_b = f"eff-partial-commit-{uuid4().hex}"
            br_b = deterministic_branch_name(eff_b)
            assert client.post(
                f"/repos/{repo}/branches", headers=admin_headers,
                json={"new_branch_name": br_b, "old_ref_name": base_sha},
            ).status_code == 201
            updated_yaml = _INITIAL_DR_YAML.replace("maxConnections: 20", "maxConnections: 200")
            put_b = client.put(
                f"/repos/{repo}/contents/mesh/destination-rule.yaml", headers=admin_headers,
                json={
                    "branch": br_b,
                    "content": base64.b64encode(updated_yaml.encode("utf-8")).decode("ascii"),
                    "message": f"remediation: partial commit\n\nEffect-Key: {eff_b}\n",
                    "sha": blob_sha,
                },
            )
            assert put_b.status_code == 200, put_b.text
            commit_sha_b = put_b.json()["commit"]["sha"]
            assert adapter.lookup(eff_b, ctx).detail == "authoritative:commit_without_pr"
            rec_b = adapter.execute(cmd, eff_b, 3, ctx)
            assert rec_b.status is ReceiptStatus.PENDING
            assert rec_b.provider_ref and rec_b.provider_ref.endswith(f"@{commit_sha_b}")

            # 4. Foreign commit on same branch hash (wrong Effect-Key) -> refused, never overwritten.
            eff_foreign = f"eff-foreign-{uuid4().hex}"
            br_foreign = deterministic_branch_name(eff_foreign)
            assert client.post(
                f"/repos/{repo}/branches", headers=admin_headers,
                json={"new_branch_name": br_foreign, "old_ref_name": base_sha},
            ).status_code == 201
            assert client.put(
                f"/repos/{repo}/contents/mesh/destination-rule.yaml", headers=admin_headers,
                json={
                    "branch": br_foreign,
                    "content": base64.b64encode(updated_yaml.encode("utf-8")).decode("ascii"),
                    "message": "unrelated manual commit without matching effect key",
                    "sha": blob_sha,
                },
            ).status_code == 200
            assert adapter.lookup(eff_foreign, ctx).status is ReceiptStatus.REFUSED
            refused_foreign = adapter.execute(cmd, eff_foreign, 4, ctx)
            assert refused_foreign.status is ReceiptStatus.REFUSED
        finally:
            client.delete(f"/repos/{repo}", headers=admin_headers)


def test_gitops_compensation_pre_merge_post_merge_and_conflict_refusal():
    admin_token_file = _secret_path("CHA_BAGAN_GITEA_TOKEN_FILE")
    reviewer_token_file = _secret_path("CHA_BAGAN_GITEA_REVIEWER_TOKEN_FILE")
    admin_headers = {"Authorization": f"token {admin_token_file.read_text(encoding='utf-8').strip()}"}
    reviewer_headers = {"Authorization": f"token {reviewer_token_file.read_text(encoding='utf-8').strip()}"}

    with httpx.Client(base_url=f"{_GITEA_URL}/api/v1", timeout=10.0) as client:
        owner = client.get("/user", headers=admin_headers).json()["login"]
        reviewer = client.get("/user", headers=reviewer_headers).json()["login"]
        repo, base_sha, _ = _create_disposable_repo(client, admin_headers, owner, reviewer)
        try:
            adapter = GiteaGitOpsRemediation(GitOpsConfig(
                base_url=_GITEA_URL,
                token_file=admin_token_file,
                allowed_repos=frozenset({repo}),
                permitted_fields=_PERMITTED,
            ))
            ctx = _ctx(repo)
            changes = {"spec.trafficPolicy.connectionPool.tcp.maxConnections": 200}
            cmd = CommandRequest("open_revert_pr", "inc-c", ctx.run_id, payload={
                "repo": repo, "file_path": "mesh/destination-rule.yaml",
                "target_revision": base_sha, "changes": changes,
            })

            # 1. Pre-merge compensation closes PR and deletes owned temporary branch.
            eff_open = f"eff-premerge-{uuid4().hex}"
            open_receipt = adapter.execute(cmd, eff_open, 1, ctx)
            assert open_receipt.status is ReceiptStatus.PENDING
            undo_open = adapter.undo(open_receipt, f"undo-{eff_open}", ctx)
            assert undo_open.review_required is False
            assert undo_open.receipt is not None and undo_open.receipt.status is ReceiptStatus.COMPENSATED
            assert adapter.lookup(eff_open, ctx).status is ReceiptStatus.COMPENSATED
            assert client.get(
                f"/repos/{repo}/branches/{deterministic_branch_name(eff_open)}",
                headers=admin_headers,
            ).status_code == 404

            # 2. Post-merge compensation opens compensating PR as PENDING (never COMPENSATED!).
            eff_merged = f"eff-postmerge-{uuid4().hex}"
            pr_receipt = adapter.execute(cmd, eff_merged, 2, ctx)
            assert pr_receipt.provider_ref
            pr_num = int(pr_receipt.provider_ref.split(":", 1)[1].split("@", 1)[0])
            # Merge directly in this isolated compensation test repo (no branch protection here).
            # Wait briefly for Gitea's background mergeability check after PR creation.
            merge_status = 0
            for _ in range(15):
                merge_resp = client.post(
                    f"/repos/{repo}/pulls/{pr_num}/merge",
                    headers=admin_headers, json={"Do": "merge"},
                )
                merge_status = merge_resp.status_code
                if merge_status == 200:
                    break
                time.sleep(0.2)
            assert merge_status == 200

            undo_key = f"undo-{eff_merged}"
            comp = adapter.undo(pr_receipt, undo_key, ctx)
            assert comp.review_required is True
            assert comp.receipt is not None and comp.receipt.status is ReceiptStatus.PENDING
            # Duplicate undo returns same PENDING compensating PR without duplicating.
            comp_dup = adapter.undo(pr_receipt, undo_key, ctx)
            assert comp_dup.receipt is not None and comp_dup.receipt.provider_ref == comp.receipt.provider_ref

            # 3. Subsequent conflicting edit on main -> refuse automatic compensation!
            cur_file = client.get(
                f"/repos/{repo}/contents/mesh/destination-rule.yaml",
                headers=admin_headers, params={"ref": "main"},
            ).json()
            conflict_yaml = base64.b64decode(cur_file["content"]).decode("utf-8").replace(
                "maxConnections: 200", "maxConnections: 350",
            )
            assert client.put(
                f"/repos/{repo}/contents/mesh/destination-rule.yaml", headers=admin_headers,
                json={
                    "branch": "main",
                    "content": base64.b64encode(conflict_yaml.encode("utf-8")).decode("ascii"),
                    "message": "human: emergency bump to 350",
                    "sha": cur_file["sha"],
                },
            ).status_code == 200

            conflict_step = EffectReceipt(
                pr_receipt.command_id, ReceiptStatus.APPLIED, eff_merged, repo,
                before=pr_receipt.before, after=pr_receipt.after,
            )
            conflict_undo = adapter.undo(conflict_step, f"undo-conflict-{uuid4().hex}", ctx)
            assert conflict_undo.receipt is None
            assert conflict_undo.review_required is True
            assert "COMPENSATION_CONFLICT" in (conflict_undo.reason or "")
        finally:
            client.delete(f"/repos/{repo}", headers=admin_headers)
