"""Isolated Gitea runtime, branch-protection, PR approval, and restart persistence probe."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from backend.contracts import SyncObservation

_GITEA_URL = os.getenv("CHA_BAGAN_GITEA_URL", "http://127.0.0.1:13000")
_COMPOSE_FILE = Path(__file__).resolve().parents[3] / "infrastructure" / "platform-gitea.compose.yml"


def _read_secret(env_var: str) -> str:
    path = os.getenv(env_var)
    if not path:
        pytest.skip(f"{env_var} is not set")
    return Path(path).read_text(encoding="utf-8").strip()


def _make_askpass(tmp_path: Path, token_file: str) -> Path:
    helper = tmp_path / "askpass.py"
    helper.write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "prompt = sys.argv[1].lower() if len(sys.argv) > 1 else ''\n"
        "if 'username' in prompt:\n"
        "    print('cha-bagan-admin')\n"
        "else:\n"
        f"    print(Path({token_file!r}).read_text(encoding='utf-8').strip())\n",
        encoding="utf-8",
    )
    wrapper = tmp_path / "askpass.cmd"
    wrapper.write_text(f'@"{sys.executable}" "{helper}" %*\n', encoding="utf-8")
    return wrapper


def _wait_gitea_healthy(timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(f"{_GITEA_URL}/api/v1/version", timeout=2.0)
            if resp.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise AssertionError("Gitea did not become healthy after restart")


def test_gitea_repo_branch_protection_non_admin_approval_merge_and_restart(tmp_path: Path):
    assert _GITEA_URL.startswith("http://127.0.0.1:")
    admin_token = _read_secret("CHA_BAGAN_GITEA_TOKEN_FILE")
    reviewer_token = _read_secret("CHA_BAGAN_GITEA_REVIEWER_TOKEN_FILE")
    token_file = os.environ["CHA_BAGAN_GITEA_TOKEN_FILE"]

    admin_headers = {"Authorization": f"token {admin_token}"}
    reviewer_headers = {"Authorization": f"token {reviewer_token}"}

    with httpx.Client(base_url=f"{_GITEA_URL}/api/v1", timeout=10.0) as client:
        admin_user = client.get("/user", headers=admin_headers)
        assert admin_user.status_code == 200 and admin_user.json()["is_admin"] is True
        reviewer_user = client.get("/user", headers=reviewer_headers)
        assert reviewer_user.status_code == 200 and reviewer_user.json()["is_admin"] is False
        owner = admin_user.json()["login"]
        reviewer = reviewer_user.json()["login"]
        assert owner != reviewer

        repo = f"step6-probe-{uuid4().hex[:8]}"
        created = client.post(
            "/user/repos",
            headers=admin_headers,
            json={"name": repo, "auto_init": True, "default_branch": "main", "private": True},
        )
        assert created.status_code == 201, created.text

        try:
            collab = client.put(
                f"/repos/{owner}/{repo}/collaborators/{reviewer}",
                headers=admin_headers,
                json={"permission": "write"},
            )
            assert collab.status_code in (200, 204), collab.text

            # Clone, branch, commit, and push using GIT_ASKPASS (never embedding tokens in remote URLs).
            askpass = _make_askpass(tmp_path, token_file)
            git_env = {
                **os.environ,
                "GIT_ASKPASS": str(askpass),
                "GIT_TERMINAL_PROMPT": "0",
                "GCM_INTERACTIVE": "never",
            }
            clone_url = f"{_GITEA_URL}/{owner}/{repo}.git"
            repo_dir = tmp_path / repo
            subprocess.run(["git", "-c", "credential.helper=", "clone", clone_url, str(repo_dir)],
                           env=git_env, check=True, capture_output=True, text=True, timeout=20)
            git_config = (repo_dir / ".git" / "config").read_text(encoding="utf-8")
            assert admin_token not in git_config
            assert reviewer_token not in git_config
            assert clone_url in git_config

            subprocess.run(["git", "config", "user.name", "Step6 Probe"],
                           cwd=repo_dir, check=True, capture_output=True, timeout=10)
            subprocess.run(["git", "config", "user.email", "probe@cha-bagan.local"],
                           cwd=repo_dir, check=True, capture_output=True, timeout=10)
            subprocess.run(["git", "checkout", "-b", "feat/step6-probe"],
                           cwd=repo_dir, check=True, capture_output=True, timeout=10)
            (repo_dir / "probe.txt").write_text("step6 validation\n", encoding="utf-8")
            subprocess.run(["git", "add", "probe.txt"],
                           cwd=repo_dir, check=True, capture_output=True, timeout=10)
            subprocess.run(["git", "commit", "-m", "test: step6 probe"],
                           cwd=repo_dir, check=True, capture_output=True, timeout=10)
            subprocess.run(["git", "-c", "credential.helper=", "push", "-u", "origin", "feat/step6-probe"],
                           cwd=repo_dir, env=git_env, check=True, capture_output=True, text=True, timeout=20)

            # Protect main: require 1 approval and required test status check.
            prot = client.post(
                f"/repos/{owner}/{repo}/branch_protections",
                headers=admin_headers,
                json={
                    "branch_name": "main",
                    "enable_push": False,
                    "required_approvals": 1,
                    "enable_status_check": True,
                    "status_check_contexts": ["test/step6-probe"],
                    "block_on_rejected_reviews": True,
                },
            )
            assert prot.status_code == 201, prot.text

            pr_resp = client.post(
                f"/repos/{owner}/{repo}/pulls",
                headers=admin_headers,
                json={
                    "title": "Step 6 PR validation",
                    "body": "Automated disposable probe PR",
                    "base": "main",
                    "head": "feat/step6-probe",
                },
            )
            assert pr_resp.status_code == 201, pr_resp.text
            pr_data = pr_resp.json()
            pr_index = pr_data["number"]
            head_sha = pr_data["head"]["sha"]

            # Premature merge 1: blocked (missing both status check and approval).
            blocked_1 = client.post(
                f"/repos/{owner}/{repo}/pulls/{pr_index}/merge",
                headers=admin_headers,
                json={"Do": "merge"},
            )
            assert blocked_1.status_code in (405, 409), blocked_1.text

            # Submit explicitly labeled test status check (not real CI execution).
            status_resp = client.post(
                f"/repos/{owner}/{repo}/statuses/{head_sha}",
                headers=admin_headers,
                json={
                    "state": "success",
                    "context": "test/step6-probe",
                    "description": "TEST STATUS ONLY (not real CI execution)",
                },
            )
            assert status_resp.status_code == 201, status_resp.text
            combined = client.get(f"/repos/{owner}/{repo}/commits/{head_sha}/status",
                                  headers=admin_headers)
            assert combined.status_code == 200 and combined.json()["state"] == "success"

            # Premature merge 2: still blocked without non-admin reviewer approval.
            blocked_2 = client.post(
                f"/repos/{owner}/{repo}/pulls/{pr_index}/merge",
                headers=admin_headers,
                json={"Do": "merge"},
            )
            assert blocked_2.status_code in (405, 409), blocked_2.text

            # Separate non-admin reviewer approves PR.
            review_resp = client.post(
                f"/repos/{owner}/{repo}/pulls/{pr_index}/reviews",
                headers=reviewer_headers,
                json={"event": "APPROVED", "body": "Approved by non-admin reviewer"},
            )
            assert review_resp.status_code == 200, review_resp.text

            # Merge now succeeds.
            merged = client.post(
                f"/repos/{owner}/{repo}/pulls/{pr_index}/merge",
                headers=admin_headers,
                json={"Do": "merge"},
            )
            assert merged.status_code == 200, merged.text

            pr_after = client.get(f"/repos/{owner}/{repo}/pulls/{pr_index}",
                                  headers=admin_headers).json()
            assert pr_after["merged"] is True
            merge_sha = pr_after["merge_commit_sha"]
            assert merge_sha

            # Restart Gitea container and verify repository/PR/commit persistence.
            subprocess.run(
                ["docker", "compose", "-p", "cha-bagan-gitea",
                 "-f", str(_COMPOSE_FILE), "restart"],
                check=True, capture_output=True, text=True,
            )
            _wait_gitea_healthy()

            branch_after = client.get(f"/repos/{owner}/{repo}/branches/main",
                                      headers=admin_headers)
            assert branch_after.status_code == 200
            assert branch_after.json()["commit"]["id"] == merge_sha

            # Git merge != deployment synchronization; applied_sha and synced remain None.
            sync_obs = SyncObservation(
                target=f"{owner}/{repo}",
                desired_sha=merge_sha,
                applied_sha=None,
                synced=None,
                observed_at=datetime.now(UTC).isoformat(),
                detail="Git merge verified in Gitea; no deployment controller observed",
            )
            assert sync_obs.desired_sha == merge_sha
            assert sync_obs.applied_sha is None and sync_obs.synced is None
        finally:
            client.delete(f"/repos/{owner}/{repo}", headers=admin_headers)
