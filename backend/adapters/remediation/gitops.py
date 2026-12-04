"""Contract-compliant GitOps remediation adapter for isolated local Gitea repositories.

Adapter-level validation (allowlisted repos, safe paths, permitted fields, base revision,
preview binding, and branch ownership) is strictly separate from authoritative incident
safety authorization in `backend/application/` and `backend/domain/safety/`.
Incident-triggered real remediation remains disabled until authoritative guards and
trusted authentication are wired.
"""

from __future__ import annotations

import base64
import copy
import difflib
import hashlib
import json
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import yaml

from backend.contracts import (
    CommandRequest,
    DiffAndGuards,
    EffectReceipt,
    EffectState,
    GuardEntry,
    GuardOutcome,
    GuardTrace,
    ReceiptOrReview,
    ReceiptStatus,
    RunContext,
    SyncObservation,
    canonical_payload_digest,
)

AUTHORITATIVE_NOT_FOUND = "authoritative:not_found"
_ALLOWED_EXTENSIONS = frozenset({".yaml", ".yml", ".json"})


class CircuitOpenError(RuntimeError):
    """Raised when the outbound Gitea circuit breaker is open."""


class OutboundTransportError(RuntimeError):
    """Raised when an outbound Gitea API request fails or times out."""


@dataclass(frozen=True)
class GitOpsConfig:
    """Configuration for loopback Gitea GitOps remediation against allowlisted repos."""

    base_url: str
    token_file: Path
    allowed_repos: frozenset[str]
    permitted_fields: frozenset[str]
    allowed_path_prefixes: tuple[str, ...] = ("config/", "mesh/", "manifests/", "k8s/")
    base_branch: str = "main"
    timeout_s: float = 5.0
    max_get_retries: int = 2
    retry_backoff_s: float = 0.1
    max_concurrency: int = 4
    circuit_failure_threshold: int = 3
    circuit_cooldown_s: float = 15.0

    def __post_init__(self) -> None:
        if not (self.base_url.startswith("http://127.0.0.1:") or self.base_url.startswith("http://localhost:")):
            raise ValueError("Gitea GitOps adapter requires a loopback base_url")
        if self.timeout_s <= 0 or self.max_concurrency <= 0 or self.max_get_retries < 0:
            raise ValueError("Invalid timeout, concurrency, or retry budget")


class _CircuitBreaker:
    """Thread-safe outbound failure circuit breaker."""

    def __init__(self, threshold: int, cooldown_s: float) -> None:
        self._lock = threading.Lock()
        self._threshold = max(1, threshold)
        self._cooldown_s = max(0.0, cooldown_s)
        self._failures = 0
        self._opened_until = 0.0

    def before_call(self) -> None:
        with self._lock:
            if self._opened_until > time.monotonic():
                raise CircuitOpenError("Outbound Gitea circuit breaker is open")

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_until = 0.0

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self._threshold:
                self._opened_until = time.monotonic() + self._cooldown_s


def deterministic_branch_name(effect_key: str, *, compensating: bool = False) -> str:
    prefix = "remediation-undo" if compensating else "remediation"
    digest = hashlib.sha256(effect_key.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}/{digest}"


def _effect_marker(effect_key: str) -> str:
    return f"Effect-Key: {effect_key}"


def _has_exact_effect_marker(text: str | None, effect_key: str) -> bool:
    if not text:
        return False
    marker = _effect_marker(effect_key)
    return any(line.strip() == marker for line in text.splitlines())


def _safe_relative_path(file_path: str, allowed_prefixes: tuple[str, ...]) -> tuple[bool, str]:
    if not file_path or file_path.startswith(("/", "\\")) or "\\" in file_path:
        return False, "File path must be a normalized relative POSIX path"
    if any(ord(ch) < 32 for ch in file_path):
        return False, "File path contains control characters"
    parts = file_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False, "File path contains traversal or empty segments"
    suffix = Path(file_path).suffix.lower()
    if suffix not in _ALLOWED_EXTENSIONS:
        return False, f"Unsupported config file extension: {suffix}"
    if allowed_prefixes and not any(file_path.startswith(prefix) for prefix in allowed_prefixes):
        return False, "File path is outside permitted configuration prefixes"
    return True, "ok"


def _parse_json_strict(raw: str) -> dict[str, Any]:
    def _reject_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for k, v in pairs:
            if k in result:
                raise ValueError(f"Duplicate JSON key detected: {k}")
            result[k] = v
        return result

    parsed = json.loads(raw, object_pairs_hook=_reject_dups)
    if not isinstance(parsed, dict):
        raise TypeError("Configuration root must be a JSON object")
    return parsed


def _parse_yaml_strict(raw: str) -> dict[str, Any]:
    # Reject explicit YAML tags, anchors, aliases, and multi-document streams.
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped in ("---", "...") and line != raw.splitlines()[0]:
            raise ValueError("Multi-document YAML streams are not permitted")
        if "!!" in line or " &" in line or " *" in line:
            raise ValueError("YAML tags, anchors, and aliases are not permitted")
    docs = list(yaml.safe_load_all(raw))
    if len(docs) != 1 or not isinstance(docs[0], dict):
        raise ValueError("Configuration must be a single YAML mapping")
    return docs[0]


def _parse_config(file_path: str, raw: str) -> dict[str, Any]:
    suffix = Path(file_path).suffix.lower()
    if suffix == ".json":
        return _parse_json_strict(raw)
    return _parse_yaml_strict(raw)


def _dump_config(file_path: str, doc: dict[str, Any]) -> str:
    suffix = Path(file_path).suffix.lower()
    if suffix == ".json":
        return json.dumps(doc, indent=2, sort_keys=False) + "\n"
    return yaml.safe_dump(doc, sort_keys=False, default_flow_style=False)


def _flatten_leaves(doc: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(doc, dict):
        for k, v in doc.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, dict):
                out.update(_flatten_leaves(v, key))
            else:
                out[key] = v
    return out


def _get_field(doc: dict[str, Any], dotted_path: str) -> tuple[bool, Any]:
    parts = dotted_path.split(".")
    if not parts or any(not p for p in parts):
        return False, None
    cur: Any = doc
    for part in parts[:-1]:
        if not isinstance(cur, dict) or part not in cur:
            return False, None
        cur = cur[part]
    if not isinstance(cur, dict) or parts[-1] not in cur:
        return False, None
    value = cur[parts[-1]]
    if isinstance(value, (dict, list)):
        return False, None
    return True, value


def _set_field(doc: dict[str, Any], dotted_path: str, new_value: Any) -> None:
    if isinstance(new_value, (dict, list)):
        raise TypeError(f"Only scalar configuration values are permitted for {dotted_path}")
    parts = dotted_path.split(".")
    cur: Any = doc
    for part in parts[:-1]:
        cur = cur[part]
    cur[parts[-1]] = new_value


def compute_action_digest(
    repo: str, file_path: str, target_revision: str, changes: dict[str, Any],
) -> str:
    return canonical_payload_digest({
        "repo": repo,
        "file_path": file_path,
        "target_revision": target_revision,
        "changes": changes,
    })


def compute_preview_digest(
    repo: str,
    base_branch: str,
    target_revision: str,
    file_path: str,
    changes: dict[str, Any],
    before: dict[str, Any],
    after: dict[str, Any],
    action_digest: str,
) -> str:
    return canonical_payload_digest({
        "repo": repo,
        "base_branch": base_branch,
        "target_revision": target_revision,
        "file_path": file_path,
        "changes": changes,
        "before": before,
        "after": after,
        "action_digest": action_digest,
    })


class GiteaGitOpsRemediation:
    """Contract-compliant GitOps Remediation adapter backed by local loopback Gitea.

    Does NOT authorize incident mutations on its own (`simulated = False`); remains
    blocked from incident-triggered worker execution until authoritative safety wiring.
    """

    simulated = False
    provider_idempotent = True
    supports_authoritative_not_found = True

    def __init__(
        self,
        config: GitOpsConfig,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.config = config
        self._transport = transport
        self._semaphore = threading.BoundedSemaphore(config.max_concurrency)
        self._circuit = _CircuitBreaker(
            config.circuit_failure_threshold, config.circuit_cooldown_s,
        )

    def _headers(self) -> dict[str, str]:
        token = self.config.token_file.read_text(encoding="utf-8").strip()
        if not token:
            raise ValueError("Gitea token file is empty")
        return {"Authorization": f"token {token}", "Accept": "application/json"}

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        self._circuit.before_call()
        timeout = httpx.Timeout(self.config.timeout_s)
        attempts = (1 + self.config.max_get_retries) if method == "GET" else 1
        last_exc: Exception | None = None
        for attempt in range(attempts):
            with self._semaphore:
                try:
                    with httpx.Client(
                        base_url=f"{self.config.base_url.rstrip('/')}/api/v1",
                        timeout=timeout,
                        transport=self._transport,
                    ) as client:
                        resp = client.request(
                            method, path, headers=self._headers(),
                            json=json_body, params=params,
                        )
                    if resp.status_code >= 500:
                        self._circuit.record_failure()
                        if attempt + 1 < attempts:
                            time.sleep(self.config.retry_backoff_s * (attempt + 1))
                            continue
                        raise OutboundTransportError(
                            f"Gitea {method} {path} returned {resp.status_code}"
                        )
                    self._circuit.record_success()
                    return resp
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    self._circuit.record_failure()
                    last_exc = exc
                    if attempt + 1 < attempts:
                        time.sleep(self.config.retry_backoff_s * (attempt + 1))
                        continue
                    raise OutboundTransportError(
                        f"Gitea {method} {path} transport failure: {type(exc).__name__}"
                    ) from exc
        raise OutboundTransportError(f"Gitea {method} {path} failed: {type(last_exc).__name__}")

    def _get_branch_head(self, repo: str, branch: str) -> dict[str, Any] | None:
        resp = self._request("GET", f"/repos/{repo}/branches/{branch}")
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise OutboundTransportError(f"Branch lookup failed ({resp.status_code})")
        return resp.json()

    def _get_file(self, repo: str, file_path: str, ref: str) -> tuple[str, str] | None:
        resp = self._request("GET", f"/repos/{repo}/contents/{file_path}", params={"ref": ref})
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise OutboundTransportError(f"File fetch failed ({resp.status_code})")
        body = resp.json()
        content = base64.b64decode(body["content"]).decode("utf-8")
        return content, str(body["sha"])

    def _find_pr_for_branch(
        self, repo: str, branch_name: str, effect_key: str | None = None,
    ) -> dict[str, Any] | None:
        resp = self._request("GET", f"/repos/{repo}/pulls", params={"state": "all", "limit": 50})
        if resp.status_code != 200:
            raise OutboundTransportError(f"PR list failed ({resp.status_code})")
        prs = resp.json()
        for pr in prs:
            if (pr.get("head") or {}).get("ref") == branch_name:
                return pr
        if effect_key:
            for pr in prs:
                if _has_exact_effect_marker(pr.get("body"), effect_key):
                    return pr
        return None

    def _evaluate_preview(
        self, command: CommandRequest,
    ) -> tuple[DiffAndGuards, dict[str, Any] | None]:
        payload = command.payload
        repo = str(payload.get("repo") or command.target or "")
        file_path = str(payload.get("file_path") or "")
        target_revision = str(payload.get("target_revision") or "")
        changes = payload.get("changes")
        guards: list[GuardEntry] = []

        if repo not in self.config.allowed_repos:
            guards.append(GuardEntry(
                "adapter_repo_allowlist", GuardOutcome.REFUSE, "UNAUTHORIZED_REPO",
                f"Repository '{repo}' is not in the adapter allowlist",
            ))
        path_ok, path_msg = _safe_relative_path(file_path, self.config.allowed_path_prefixes)
        if not path_ok:
            guards.append(GuardEntry(
                "adapter_path_policy", GuardOutcome.REFUSE, "INVALID_PATH", path_msg,
            ))
        if not isinstance(changes, dict) or not changes:
            guards.append(GuardEntry(
                "adapter_field_policy", GuardOutcome.REFUSE, "INVALID_CHANGES",
                "Non-empty field changes mapping is required",
            ))
        else:
            disallowed = sorted(set(changes) - self.config.permitted_fields)
            if disallowed:
                guards.append(GuardEntry(
                    "adapter_field_policy", GuardOutcome.REFUSE, "UNAUTHORIZED_FIELD",
                    f"Disallowed configuration fields: {', '.join(disallowed)}",
                ))
        if not target_revision:
            guards.append(GuardEntry(
                "adapter_base_revision", GuardOutcome.REFUSE, "MISSING_TARGET_REVISION",
                "Expected target_revision SHA is required",
            ))

        if guards:
            return DiffAndGuards(
                target=repo or "unknown",
                diff={"adapter_validation_only": True, "authoritative_incident_auth": False},
                guards=GuardTrace(tuple(guards), GuardOutcome.REFUSE),
            ), None

        branch_info = self._get_branch_head(repo, self.config.base_branch)
        if branch_info is None:
            guards.append(GuardEntry(
                "adapter_base_revision", GuardOutcome.REFUSE, "UNKNOWN_BASE_BRANCH",
                f"Base branch '{self.config.base_branch}' not found",
            ))
            return DiffAndGuards(repo, {"adapter_validation_only": True},
                                 GuardTrace(tuple(guards), GuardOutcome.REFUSE)), None

        live_head = str(branch_info["commit"]["id"])
        if live_head != target_revision:
            guards.append(GuardEntry(
                "adapter_base_revision", GuardOutcome.REFUSE, "STALE_REVISION",
                f"Base head {live_head} differs from target_revision {target_revision}",
            ))
            return DiffAndGuards(
                repo, {"live_head": live_head, "target_revision": target_revision,
                       "adapter_validation_only": True},
                GuardTrace(tuple(guards), GuardOutcome.REFUSE),
            ), None

        fetched = self._get_file(repo, file_path, target_revision)
        if fetched is None:
            guards.append(GuardEntry(
                "adapter_path_policy", GuardOutcome.REFUSE, "FILE_NOT_FOUND",
                f"File '{file_path}' does not exist at {target_revision}",
            ))
            return DiffAndGuards(repo, {"adapter_validation_only": True},
                                 GuardTrace(tuple(guards), GuardOutcome.REFUSE)), None

        raw_before, blob_sha = fetched
        try:
            doc_before = _parse_config(file_path, raw_before)
        except (TypeError, ValueError, yaml.YAMLError, json.JSONDecodeError) as exc:
            guards.append(GuardEntry(
                "adapter_parse_policy", GuardOutcome.REFUSE, "UNSAFE_OR_INVALID_CONFIG",
                str(exc),
            ))
            return DiffAndGuards(repo, {"adapter_validation_only": True},
                                 GuardTrace(tuple(guards), GuardOutcome.REFUSE)), None

        doc_after = copy.deepcopy(doc_before)
        before_vals: dict[str, Any] = {}
        after_vals: dict[str, Any] = {}
        assert isinstance(changes, dict)
        for field_path, new_val in changes.items():
            ok, old_val = _get_field(doc_before, field_path)
            if not ok:
                guards.append(GuardEntry(
                    "adapter_field_policy", GuardOutcome.REFUSE, "AMBIGUOUS_OR_MISSING_FIELD",
                    f"Field '{field_path}' does not resolve to an existing scalar leaf",
                ))
                continue
            try:
                _set_field(doc_after, field_path, new_val)
            except (TypeError, ValueError) as exc:
                guards.append(GuardEntry(
                    "adapter_field_policy", GuardOutcome.REFUSE, "INVALID_FIELD_VALUE", str(exc),
                ))
                continue
            before_vals[field_path] = old_val
            after_vals[field_path] = new_val

        if guards:
            return DiffAndGuards(repo, {"adapter_validation_only": True},
                                 GuardTrace(tuple(guards), GuardOutcome.REFUSE)), None

        # Verify zero unexpected field changes occurred during serialization round-trip.
        raw_after = _dump_config(file_path, doc_after)
        reparsed_after = _parse_config(file_path, raw_after)
        leaves_before = _flatten_leaves(doc_before)
        leaves_after = _flatten_leaves(reparsed_after)
        mutated_keys = {
            k for k in (set(leaves_before) | set(leaves_after))
            if leaves_before.get(k) != leaves_after.get(k)
        }
        unexpected = mutated_keys - set(changes)
        if unexpected:
            guards.append(GuardEntry(
                "adapter_diff_policy", GuardOutcome.REFUSE, "UNEXPECTED_FILE_CHANGE",
                f"Unexpected fields mutated: {', '.join(sorted(unexpected))}",
            ))
            return DiffAndGuards(repo, {"adapter_validation_only": True},
                                 GuardTrace(tuple(guards), GuardOutcome.REFUSE)), None

        action_digest = compute_action_digest(repo, file_path, target_revision, changes)
        if payload.get("action_digest") and payload["action_digest"] != action_digest:
            guards.append(GuardEntry(
                "adapter_preview_binding", GuardOutcome.REFUSE, "ACTION_DIGEST_MISMATCH",
                "Supplied action_digest does not match validated repo/file/revision/changes",
            ))
            return DiffAndGuards(repo, {"adapter_validation_only": True},
                                 GuardTrace(tuple(guards), GuardOutcome.REFUSE)), None

        preview_digest = compute_preview_digest(
            repo, self.config.base_branch, target_revision, file_path,
            changes, before_vals, after_vals, action_digest,
        )
        if payload.get("approved_preview_digest") and payload["approved_preview_digest"] != preview_digest:
            guards.append(GuardEntry(
                "adapter_preview_binding", GuardOutcome.REFUSE, "PREVIEW_MISMATCH",
                "Current repository state no longer matches approved preview digest",
            ))
            return DiffAndGuards(repo, {"adapter_validation_only": True},
                                 GuardTrace(tuple(guards), GuardOutcome.REFUSE)), None

        unified = "".join(difflib.unified_diff(
            raw_before.splitlines(keepends=True),
            raw_after.splitlines(keepends=True),
            fromfile=f"a/{file_path}",
            tofile=f"b/{file_path}",
        ))
        pass_guards = (
            GuardEntry("adapter_repo_allowlist", GuardOutcome.PASS, "OK", "Repo allowlisted"),
            GuardEntry("adapter_path_policy", GuardOutcome.PASS, "OK", "Path and format valid"),
            GuardEntry("adapter_field_policy", GuardOutcome.PASS, "OK", "Only permitted fields mutated"),
            GuardEntry("adapter_base_revision", GuardOutcome.PASS, "OK", "Target revision matches base"),
        )
        diff_dict = {
            "repo": repo,
            "base_branch": self.config.base_branch,
            "target_revision": target_revision,
            "file_path": file_path,
            "before": before_vals,
            "after": after_vals,
            "unified_diff": unified,
            "action_digest": action_digest,
            "preview_digest": preview_digest,
            "base_blob_sha": blob_sha,
            "adapter_validation_only": True,
            "authoritative_incident_auth": False,
        }
        plan = {
            **diff_dict,
            "raw_after": raw_after,
            "changes": dict(changes),
        }
        return DiffAndGuards(repo, diff_dict, GuardTrace(pass_guards, GuardOutcome.PASS)), plan

    def preview(self, command: CommandRequest, context: RunContext) -> DiffAndGuards:
        result, _ = self._evaluate_preview(command)
        return result

    def _lookup_repo(
        self, repo: str, effect_key: str, *, compensating: bool = False,
    ) -> EffectState:
        branch_name = deterministic_branch_name(effect_key, compensating=compensating)
        try:
            pr = self._find_pr_for_branch(repo, branch_name, effect_key)
            if pr is not None:
                if not _has_exact_effect_marker(pr.get("body"), effect_key):
                    return EffectState(
                        effect_key, ReceiptStatus.REFUSED,
                        provider_ref=f"pr:{pr['number']}",
                        detail="branch_ownership_conflict:pr_effect_key_mismatch",
                    )
                num = pr["number"]
                if pr.get("merged"):
                    return EffectState(
                        effect_key, ReceiptStatus.APPLIED,
                        provider_ref=f"pr:{num}@{pr.get('merge_commit_sha')}",
                        detail="authoritative:pr_merged",
                    )
                if pr.get("state") == "open":
                    head_sha = (pr.get("head") or {}).get("sha")
                    return EffectState(
                        effect_key, ReceiptStatus.PENDING,
                        provider_ref=f"pr:{num}@{head_sha}",
                        detail="authoritative:pr_open",
                    )
                return EffectState(
                    effect_key, ReceiptStatus.COMPENSATED,
                    provider_ref=f"pr:{num}",
                    detail="authoritative:pr_closed",
                )
            branch = self._get_branch_head(repo, branch_name)
            if branch is None:
                return EffectState(effect_key, ReceiptStatus.UNKNOWN, detail=AUTHORITATIVE_NOT_FOUND)
            commit = branch.get("commit") or {}
            head_sha = str(commit.get("id", ""))
            msg = str(commit.get("message", ""))
            base = self._get_branch_head(repo, self.config.base_branch)
            base_sha = str((base.get("commit") or {}).get("id", "")) if base else ""
            if _has_exact_effect_marker(msg, effect_key):
                return EffectState(
                    effect_key, ReceiptStatus.PENDING,
                    provider_ref=f"branch:{branch_name}@{head_sha}",
                    detail="authoritative:commit_without_pr",
                )
            if head_sha and head_sha == base_sha:
                return EffectState(
                    effect_key, ReceiptStatus.PENDING,
                    provider_ref=f"branch:{branch_name}@{head_sha}",
                    detail="authoritative:branch_without_commit",
                )
            return EffectState(
                effect_key, ReceiptStatus.REFUSED,
                provider_ref=f"branch:{branch_name}@{head_sha}",
                detail="branch_ownership_conflict:foreign_commit",
            )
        except (CircuitOpenError, OutboundTransportError) as exc:
            return EffectState(
                effect_key, ReceiptStatus.UNKNOWN,
                detail=f"non_authoritative:{type(exc).__name__}",
            )

    def lookup(self, effect_key: str, context: RunContext) -> EffectState:
        repo = context.scope.service or ""
        if repo not in self.config.allowed_repos:
            if len(self.config.allowed_repos) == 1:
                repo = next(iter(self.config.allowed_repos))
            else:
                return EffectState(effect_key, ReceiptStatus.UNKNOWN,
                                   detail="non_authoritative:repo_not_specified")
        return self._lookup_repo(repo, effect_key)

    def execute(
        self,
        command: CommandRequest,
        effect_key: str,
        fence: int,
        context: RunContext,
    ) -> EffectReceipt:
        repo = str(command.payload.get("repo") or command.target or "")
        if repo not in self.config.allowed_repos:
            return EffectReceipt(
                f"git-{uuid4()}", ReceiptStatus.REFUSED, effect_key, repo or "unknown",
                evidence_refs=(),
            )
        branch_name = deterministic_branch_name(effect_key)

        # 1. Reconcile existing PR / partial branch / partial commit BEFORE validating base head,
        # so an already-merged or already-opened PR reconciles cleanly even if main moved later.
        existing_pr = self._find_pr_for_branch(repo, branch_name, effect_key)
        if existing_pr is not None:
            if not _has_exact_effect_marker(existing_pr.get("body"), effect_key):
                return EffectReceipt(f"git-{uuid4()}", ReceiptStatus.REFUSED, effect_key, repo)
            if existing_pr.get("merged"):
                return EffectReceipt(
                    f"git-{uuid4()}", ReceiptStatus.APPLIED, effect_key, repo,
                    provider_ref=f"pr:{existing_pr['number']}@{existing_pr.get('merge_commit_sha')}",
                    applied_at=existing_pr.get("merged_at"),
                )
            status = (ReceiptStatus.PENDING if existing_pr.get("state") == "open"
                      else ReceiptStatus.COMPENSATED)
            head_sha = (existing_pr.get("head") or {}).get("sha")
            return EffectReceipt(
                f"git-{uuid4()}", status, effect_key, repo,
                provider_ref=f"pr:{existing_pr['number']}@{head_sha}",
            )

        # 2. Validate exact preview, target revision, action digest, and permitted config changes.
        preview_res, plan = self._evaluate_preview(command)
        if preview_res.guards.effective_decision is not GuardOutcome.PASS or plan is None:
            return EffectReceipt(f"git-{uuid4()}", ReceiptStatus.REFUSED, effect_key, repo)

        file_path = plan["file_path"]
        target_revision = plan["target_revision"]
        action_digest = plan["action_digest"]
        preview_digest = plan["preview_digest"]
        raw_after = plan["raw_after"]
        blob_sha = plan["base_blob_sha"]
        before_meta = {"file_path": file_path, "target_revision": target_revision,
                       "fields": plan["before"]}
        after_meta = {"file_path": file_path, "target_revision": target_revision,
                      "fields": plan["after"], "action_digest": action_digest,
                      "preview_digest": preview_digest}

        # 3. Inspect existing branch for partial execution (branch-only or commit-only recovery).
        existing_branch = self._get_branch_head(repo, branch_name)
        commit_needed = True
        if existing_branch is None:
            created_br = self._request(
                "POST", f"/repos/{repo}/branches",
                json_body={"new_branch_name": branch_name, "old_ref_name": target_revision},
            )
            if created_br.status_code not in (200, 201):
                raise OutboundTransportError(f"Branch creation failed ({created_br.status_code})")
        else:
            head_commit = existing_branch.get("commit") or {}
            head_sha = str(head_commit.get("id", ""))
            head_msg = str(head_commit.get("message", ""))
            if head_sha == target_revision:
                # Partial execution Case A: branch created at target_revision, commit missing.
                commit_needed = True
            elif _has_exact_effect_marker(head_msg, effect_key):
                # Partial execution Case B: commit exists with exact Effect-Key; verify content matches.
                branch_file = self._get_file(repo, file_path, branch_name)
                if branch_file is None or _parse_config(file_path, branch_file[0]) != _parse_config(file_path, raw_after):
                    return EffectReceipt(f"git-{uuid4()}", ReceiptStatus.REFUSED, effect_key, repo)
                commit_needed = False
            else:
                # Unrelated branch collision — never overwrite.
                return EffectReceipt(f"git-{uuid4()}", ReceiptStatus.REFUSED, effect_key, repo)

        if commit_needed:
            commit_msg = (
                f"remediation: update {file_path}\n\n"
                f"{_effect_marker(effect_key)}\n"
                f"Action-Digest: {action_digest}\n"
                f"Preview-Digest: {preview_digest}\n"
                f"Target-Revision: {target_revision}\n"
                f"Fence: {fence}\n"
            )
            encoded = base64.b64encode(raw_after.encode("utf-8")).decode("ascii")
            put_resp = self._request(
                "PUT", f"/repos/{repo}/contents/{file_path}",
                json_body={
                    "branch": branch_name,
                    "content": encoded,
                    "message": commit_msg,
                    "sha": blob_sha,
                },
            )
            if put_resp.status_code not in (200, 201):
                raise OutboundTransportError(f"Commit failed ({put_resp.status_code})")

        pr_body = (
            f"Automated GitOps remediation proposal for `{file_path}`.\n\n"
            f"{_effect_marker(effect_key)}\n"
            f"Action-Digest: {action_digest}\n"
            f"Preview-Digest: {preview_digest}\n"
            f"Target-Revision: {target_revision}\n"
            f"Fence: {fence}\n"
        )
        pr_resp = self._request(
            "POST", f"/repos/{repo}/pulls",
            json_body={
                "title": f"Remediation: revert {file_path} ({effect_key[:16]})",
                "body": pr_body,
                "base": self.config.base_branch,
                "head": branch_name,
            },
        )
        if pr_resp.status_code not in (200, 201):
            raise OutboundTransportError(f"PR creation failed ({pr_resp.status_code})")
        pr_data = pr_resp.json()
        head_sha = (pr_data.get("head") or {}).get("sha")
        return EffectReceipt(
            command_id=f"git-{uuid4()}",
            status=ReceiptStatus.PENDING,
            effect_key=effect_key,
            target=repo,
            before=before_meta,
            after=after_meta,
            provider_ref=f"pr:{pr_data['number']}@{head_sha}",
            applied_at=datetime.now(UTC).isoformat(),
        )

    def merge_if_approved(
        self,
        repo: str,
        pr_number: int,
        *,
        expected_head_sha: str,
        expected_base_sha: str,
        required_checks: tuple[str, ...] = (),
        effect_key: str | None = None,
    ) -> EffectReceipt:
        """Merge PR only when branch protection, non-author approval, checks, and revisions match."""
        key = effect_key or f"merge-{repo}-{pr_number}"
        if repo not in self.config.allowed_repos:
            return EffectReceipt(f"merge-{uuid4()}", ReceiptStatus.REFUSED, key, repo)

        # Rely on enforced branch protection on base branch.
        prot_resp = self._request(
            "GET", f"/repos/{repo}/branch_protections/{self.config.base_branch}",
        )
        if prot_resp.status_code != 200:
            return EffectReceipt(f"merge-{uuid4()}", ReceiptStatus.REFUSED, key, repo)
        prot = prot_resp.json()
        if int(prot.get("required_approvals", 0)) < 1:
            return EffectReceipt(f"merge-{uuid4()}", ReceiptStatus.REFUSED, key, repo)
        if required_checks and not prot.get("enable_status_check"):
            return EffectReceipt(f"merge-{uuid4()}", ReceiptStatus.REFUSED, key, repo)

        pr_resp = self._request("GET", f"/repos/{repo}/pulls/{pr_number}")
        if pr_resp.status_code != 200:
            return EffectReceipt(f"merge-{uuid4()}", ReceiptStatus.REFUSED, key, repo)
        pr = pr_resp.json()
        if pr.get("state") != "open":
            return EffectReceipt(f"merge-{uuid4()}", ReceiptStatus.REFUSED, key, repo)
        if effect_key and not _has_exact_effect_marker(pr.get("body"), effect_key):
            return EffectReceipt(f"merge-{uuid4()}", ReceiptStatus.REFUSED, key, repo)

        pr_head_sha = str((pr.get("head") or {}).get("sha", ""))
        pr_base_sha = str((pr.get("base") or {}).get("sha", ""))
        base_branch_info = self._get_branch_head(repo, self.config.base_branch)
        live_base_sha = str((base_branch_info.get("commit") or {}).get("id", "")) if base_branch_info else ""
        if pr_head_sha != expected_head_sha or pr_base_sha != expected_base_sha or live_base_sha != expected_base_sha:
            return EffectReceipt(f"merge-{uuid4()}", ReceiptStatus.REFUSED, key, repo)

        # Verify distinct human reviewer APPROVED (never self-approve) and no unresolved rejection.
        pr_author = str((pr.get("user") or {}).get("login", ""))
        rev_resp = self._request("GET", f"/repos/{repo}/pulls/{pr_number}/reviews")
        if rev_resp.status_code != 200:
            return EffectReceipt(f"merge-{uuid4()}", ReceiptStatus.REFUSED, key, repo)
        latest_by_reviewer: dict[str, str] = {}
        for rev in rev_resp.json():
            reviewer = str((rev.get("user") or {}).get("login", ""))
            state = str(rev.get("state", ""))
            if reviewer and reviewer != pr_author and state in ("APPROVED", "REQUEST_CHANGES"):
                latest_by_reviewer[reviewer] = state
        if "REQUEST_CHANGES" in latest_by_reviewer.values() or "APPROVED" not in latest_by_reviewer.values():
            return EffectReceipt(f"merge-{uuid4()}", ReceiptStatus.REFUSED, key, repo)

        # Verify required passing commit statuses on exact PR head SHA.
        if required_checks:
            st_resp = self._request("GET", f"/repos/{repo}/commits/{expected_head_sha}/status")
            if st_resp.status_code != 200:
                return EffectReceipt(f"merge-{uuid4()}", ReceiptStatus.REFUSED, key, repo)
            st_body = st_resp.json()
            statuses = {s.get("context"): s.get("status") for s in (st_body.get("statuses") or [])}
            if st_body.get("state") != "success" or any(statuses.get(c) != "success" for c in required_checks):
                return EffectReceipt(f"merge-{uuid4()}", ReceiptStatus.REFUSED, key, repo)

        merge_resp = self._request(
            "POST", f"/repos/{repo}/pulls/{pr_number}/merge",
            json_body={"Do": "merge", "head_commit_id": expected_head_sha},
        )
        if merge_resp.status_code != 200:
            return EffectReceipt(f"merge-{uuid4()}", ReceiptStatus.REFUSED, key, repo)

        merged_pr = self._request("GET", f"/repos/{repo}/pulls/{pr_number}").json()
        merge_sha = merged_pr.get("merge_commit_sha")
        return EffectReceipt(
            command_id=f"merge-{uuid4()}",
            status=ReceiptStatus.APPLIED,
            effect_key=key,
            target=repo,
            provider_ref=f"pr:{pr_number}@{merge_sha}",
            applied_at=merged_pr.get("merged_at") or datetime.now(UTC).isoformat(),
        )

    def undo(
        self,
        completed_step: EffectReceipt,
        effect_key: str,
        context: RunContext,
    ) -> ReceiptOrReview:
        repo = completed_step.target
        if repo not in self.config.allowed_repos:
            return ReceiptOrReview(None, True, "Repository is not in adapter allowlist")

        orig_branch = deterministic_branch_name(completed_step.effect_key)
        orig_pr = self._find_pr_for_branch(repo, orig_branch, completed_step.effect_key)
        if orig_pr is None or not _has_exact_effect_marker(orig_pr.get("body"), completed_step.effect_key):
            return ReceiptOrReview(None, True, "Original PR not found or ownership marker mismatch")

        # Pre-merge compensation: safely close open PR and delete owned temporary branch.
        if not orig_pr.get("merged"):
            if orig_pr.get("state") == "open":
                closed = self._request(
                    "PATCH", f"/repos/{repo}/pulls/{orig_pr['number']}",
                    json_body={"state": "closed"},
                )
                if closed.status_code not in (200, 201):
                    return ReceiptOrReview(None, True, f"Failed to close PR ({closed.status_code})")
            self._request("DELETE", f"/repos/{repo}/branches/{orig_branch}")
            return ReceiptOrReview(
                receipt=EffectReceipt(
                    f"undo-{uuid4()}", ReceiptStatus.COMPENSATED, effect_key, repo,
                    provider_ref=f"pr:{orig_pr['number']}",
                    applied_at=datetime.now(UTC).isoformat(),
                ),
                review_required=False,
                reason="Unmerged PR closed and owned temporary branch deleted",
            )

        # Post-merge compensation: never rewrite Git history; open a compensating PR restoring
        # ONLY the approved affected fields, refusing if subsequent edits conflicted.
        before_meta = completed_step.before or {}
        after_meta = completed_step.after or {}
        file_path = str(before_meta.get("file_path") or after_meta.get("file_path") or "")
        before_fields = before_meta.get("fields")
        after_fields = after_meta.get("fields")
        if not file_path or not isinstance(before_fields, dict) or not isinstance(after_fields, dict) or not before_fields:
            return ReceiptOrReview(None, True, "Missing before/after field metadata for safe compensation")

        undo_branch = deterministic_branch_name(effect_key, compensating=True)
        existing_undo_pr = self._find_pr_for_branch(repo, undo_branch, effect_key)
        if existing_undo_pr is not None:
            if not _has_exact_effect_marker(existing_undo_pr.get("body"), effect_key):
                return ReceiptOrReview(None, True, "Compensating branch ownership conflict")
            if existing_undo_pr.get("merged"):
                return ReceiptOrReview(
                    receipt=EffectReceipt(
                        f"undo-{uuid4()}", ReceiptStatus.COMPENSATED, effect_key, repo,
                        provider_ref=f"pr:{existing_undo_pr['number']}@{existing_undo_pr.get('merge_commit_sha')}",
                        applied_at=existing_undo_pr.get("merged_at"),
                    ),
                    review_required=False,
                    reason="Compensating PR already merged",
                )
            head_sha = (existing_undo_pr.get("head") or {}).get("sha")
            return ReceiptOrReview(
                receipt=EffectReceipt(
                    f"undo-{uuid4()}", ReceiptStatus.PENDING, effect_key, repo,
                    provider_ref=f"pr:{existing_undo_pr['number']}@{head_sha}",
                ),
                review_required=True,
                reason="Compensating PR already open; pending human approval and merge",
            )

        base_info = self._get_branch_head(repo, self.config.base_branch)
        if base_info is None:
            return ReceiptOrReview(None, True, "Base branch unavailable")
        base_sha = str(base_info["commit"]["id"])
        fetched = self._get_file(repo, file_path, base_sha)
        if fetched is None:
            return ReceiptOrReview(None, True, f"Target file '{file_path}' missing on base branch")
        raw_cur, cur_blob_sha = fetched
        doc_cur = _parse_config(file_path, raw_cur)

        # Conflict detection: refuse automatic compensation if subsequent edits changed affected fields.
        for field_path, expected_applied_val in after_fields.items():
            ok, live_val = _get_field(doc_cur, field_path)
            if not ok or live_val != expected_applied_val:
                return ReceiptOrReview(
                    receipt=None,
                    review_required=True,
                    reason=(
                        f"COMPENSATION_CONFLICT: field '{field_path}' changed since remediation "
                        f"(expected {expected_applied_val!r}, found {live_val!r}); human review required"
                    ),
                )

        doc_restored = copy.deepcopy(doc_cur)
        for field_path, orig_val in before_fields.items():
            _set_field(doc_restored, field_path, orig_val)
        raw_restored = _dump_config(file_path, doc_restored)

        br_resp = self._request(
            "POST", f"/repos/{repo}/branches",
            json_body={"new_branch_name": undo_branch, "old_ref_name": base_sha},
        )
        if br_resp.status_code not in (200, 201):
            return ReceiptOrReview(None, True, f"Failed to create compensating branch ({br_resp.status_code})")

        encoded = base64.b64encode(raw_restored.encode("utf-8")).decode("ascii")
        commit_msg = (
            f"compensation: restore {file_path}\n\n"
            f"{_effect_marker(effect_key)}\n"
            f"Compensates: {completed_step.effect_key}\n"
        )
        put_resp = self._request(
            "PUT", f"/repos/{repo}/contents/{file_path}",
            json_body={"branch": undo_branch, "content": encoded,
                       "message": commit_msg, "sha": cur_blob_sha},
        )
        if put_resp.status_code not in (200, 201):
            return ReceiptOrReview(None, True, f"Failed to commit compensation ({put_resp.status_code})")

        pr_resp = self._request(
            "POST", f"/repos/{repo}/pulls",
            json_body={
                "title": f"Compensation: restore {file_path} ({effect_key[:16]})",
                "body": (
                    f"Compensating PR restoring affected fields in `{file_path}`.\n\n"
                    f"{_effect_marker(effect_key)}\n"
                    f"Compensates: {completed_step.effect_key}\n"
                ),
                "base": self.config.base_branch,
                "head": undo_branch,
            },
        )
        if pr_resp.status_code not in (200, 201):
            return ReceiptOrReview(None, True, f"Failed to open compensating PR ({pr_resp.status_code})")
        pr_data = pr_resp.json()
        head_sha = (pr_data.get("head") or {}).get("sha")
        # Never report COMPENSATED merely because a compensating PR was opened!
        return ReceiptOrReview(
            receipt=EffectReceipt(
                f"undo-{uuid4()}", ReceiptStatus.PENDING, effect_key, repo,
                before={"file_path": file_path, "fields": after_fields},
                after={"file_path": file_path, "fields": before_fields},
                provider_ref=f"pr:{pr_data['number']}@{head_sha}",
                applied_at=datetime.now(UTC).isoformat(),
            ),
            review_required=True,
            reason="Compensating PR opened; remains PENDING until reviewed, approved, and merged",
        )

    def sync_status(self, target: str, sha: str, context: RunContext) -> SyncObservation:
        """Report Git desired/head state honestly without inventing deployment sync."""
        now = datetime.now(UTC).isoformat()
        if target not in self.config.allowed_repos:
            return SyncObservation(
                target=target, desired_sha=sha, applied_sha=None, synced=None,
                observed_at=now, detail="Repository not in allowlist; no deployment controller observed",
            )
        branch_info = self._get_branch_head(target, self.config.base_branch)
        head_sha = str((branch_info.get("commit") or {}).get("id", "")) if branch_info else "missing"
        return SyncObservation(
            target=target,
            desired_sha=sha,
            applied_sha=None,
            synced=None,
            observed_at=now,
            detail=(
                f"git_branch={self.config.base_branch} git_head={head_sha} "
                f"git_matches_desired={head_sha == sha}; "
                "deployment_controller=none (Git merge does not imply deployment sync)"
            ),
        )
