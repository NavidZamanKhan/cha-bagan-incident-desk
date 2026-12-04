"""Genuine AST-based architectural boundary and safety-lock enforcement tests.

Enforces AGENTS.md §3 and Contract v0.1 §1/§2/§9 across the repository:
1. Pure core isolation:
   - backend/contracts/             -> stdlib + backend.contracts
   - backend/domain/                -> stdlib + backend.contracts + backend.domain
   - backend/intelligence/evidence/ -> stdlib + backend.contracts + backend.intelligence.evidence
   - backend/intelligence/agent/    -> stdlib + backend.contracts + backend.intelligence.agent
2. Adapter isolation under backend/adapters/<owner>/:
   - An adapter subpackage MUST NOT import any sibling backend.adapters.<other> package.
3. No HTTP client libraries inside pure core modules (contracts, domain, intelligence).
4. Default real-remediation lock and strict IncidentCommand mutation boundary.
5. Negative self-tests proving every AST check rejects synthetic violations.
"""

from __future__ import annotations

import ast
import pathlib
import sys

import pytest

from backend.contracts import (
    AutonomyLevel,
    InMemoryChangeEvent,
    InMemoryIncidentCommand,
    InMemoryLogQuery,
    InMemoryMetricsQuery,
    InMemoryTraceQuery,
    ObservationDigest,
    Queries,
    RawModelReply,
    RunContext,
    Scope,
    SimulationClock,
)
from backend.intelligence.agent import (
    AgentDependencies,
    AgentLoop,
    ToolRegistry,
    ToolRuntimeContext,
    WriteExecutionPolicy,
    default_fail_closed_config,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPO_ROOT / "backend"

STDLIB_TOP_LEVEL: frozenset[str] = frozenset(sys.stdlib_module_names) | {"__future__"}

FORBIDDEN_HTTP_CLIENTS: frozenset[str] = frozenset(
    {
        "urllib.request",
        "http.client",
        "httpx",
        "requests",
        "aiohttp",
    }
)

ADAPTER_SUBPACKAGES: tuple[str, ...] = (
    "telemetry",
    "changes",
    "reasoning",
    "persistence",
    "remediation",
)


def _module_name_for_path(path: pathlib.Path, repo_root: pathlib.Path = REPO_ROOT) -> str | None:
    """Resolve dotted Python module name for a file inside repo_root."""
    try:
        rel = path.resolve().relative_to(repo_root.resolve())
    except ValueError:
        return None
    parts = list(rel.with_suffix("").parts)
    if not parts:
        return None
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) if parts else None


def _resolve_relative_import(
    level: int,
    module: str | None,
    current_module: str | None,
    is_package_init: bool = False,
) -> str:
    """Resolve a relative import to a dotted module path when current_module is known."""
    if level <= 0:
        return module or ""
    if not current_module:
        return ("." * level) + (module or "")

    pkg_parts = current_module.split(".") if is_package_init else current_module.split(".")[:-1]
    ascend = level - 1
    if ascend > len(pkg_parts):
        return ("." * level) + (module or "")
    base = pkg_parts[: len(pkg_parts) - ascend]
    if module:
        return ".".join(base + module.split("."))
    return ".".join(base)


def extract_imports(
    source: str,
    *,
    current_module: str | None = None,
    is_package_init: bool = False,
) -> list[str]:
    """Extract all imported module names from Python source via AST.

    Captures `import a.b`, `from a.b import c`, `from urllib import request`
    (emitting both `urllib` and `urllib.request` when a submodule is imported),
    and relative imports (resolved against `current_module` when provided).
    """
    tree = ast.parse(source)
    imports: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_relative_import(
                node.level,
                node.module,
                current_module,
                is_package_init=is_package_init,
            )
            if base:
                imports.append(base)
            for alias in node.names:
                if alias.name == "*":
                    continue
                if base and not base.startswith("."):
                    imports.append(f"{base}.{alias.name}")
                elif base.startswith("."):
                    imports.append(f"{base}.{alias.name}" if node.module else f"{base}{alias.name}")

    return imports


def _is_http_client_import(imported: str) -> bool:
    for forbidden in FORBIDDEN_HTTP_CLIENTS:
        if imported == forbidden or imported.startswith(f"{forbidden}."):
            return True
    return False


def _default_allowed_prefixes_for_path(
    path: pathlib.Path,
    repo_root: pathlib.Path = REPO_ROOT,
) -> tuple[str, ...]:
    rel = path.resolve().relative_to(repo_root.resolve()).as_posix()
    if rel.startswith("backend/contracts/"):
        return ("backend.contracts",)
    if rel.startswith("backend/domain/"):
        return ("backend.contracts", "backend.domain")
    if rel.startswith("backend/intelligence/evidence/"):
        return ("backend.contracts", "backend.intelligence.evidence")
    if rel.startswith("backend/intelligence/agent/"):
        return ("backend.contracts", "backend.intelligence.agent")
    raise ValueError(f"Path {rel!r} is not inside a recognized pure-core boundary.")


def check_pure_core_imports(
    path: pathlib.Path,
    *,
    allowed_internal_prefixes: tuple[str, ...] | None = None,
    repo_root: pathlib.Path = REPO_ROOT,
    source_override: str | None = None,
    current_module: str | None = None,
) -> list[str]:
    """Return a list of boundary violation descriptions for a pure-core Python module."""
    prefixes = (
        allowed_internal_prefixes
        if allowed_internal_prefixes is not None
        else _default_allowed_prefixes_for_path(path, repo_root=repo_root)
    )
    resolved_module = (
        current_module if current_module is not None else _module_name_for_path(path, repo_root)
    )
    is_init = path.name == "__init__.py"
    source = source_override if source_override is not None else path.read_text(encoding="utf-8")
    imported_modules = extract_imports(
        source,
        current_module=resolved_module,
        is_package_init=is_init,
    )

    violations: list[str] = []
    seen: set[str] = set()

    for mod in imported_modules:
        if mod in seen:
            continue
        seen.add(mod)

        if _is_http_client_import(mod):
            violations.append(f"{path}: forbidden HTTP client import {mod!r}")
            continue

        if mod.startswith("."):
            violations.append(f"{path}: unresolved relative import {mod!r} crosses boundary")
            continue

        top = mod.split(".")[0]
        if top in STDLIB_TOP_LEVEL:
            continue

        if top == "backend":
            if any(mod == p or mod.startswith(f"{p}.") for p in prefixes):
                continue
            violations.append(
                f"{path}: forbidden internal import {mod!r} (allowed: {list(prefixes)})"
            )
            continue

        violations.append(f"{path}: forbidden non-stdlib third-party import {mod!r}")

    return violations


def check_adapter_isolation(
    path: pathlib.Path,
    *,
    repo_root: pathlib.Path = REPO_ROOT,
    adapter_owner: str | None = None,
    source_override: str | None = None,
    current_module: str | None = None,
) -> list[str]:
    """Verify an adapter module under backend/adapters/<owner>/ imports no sibling adapter."""
    if adapter_owner is None:
        rel_parts = path.resolve().relative_to(repo_root.resolve()).parts
        if len(rel_parts) < 4 or rel_parts[0] != "backend" or rel_parts[1] != "adapters":
            raise ValueError(f"Path {path} is not under backend/adapters/<owner>/")
        adapter_owner = rel_parts[2]

    resolved_module = (
        current_module if current_module is not None else _module_name_for_path(path, repo_root)
    )
    is_init = path.name == "__init__.py"
    source = source_override if source_override is not None else path.read_text(encoding="utf-8")
    imported_modules = extract_imports(
        source,
        current_module=resolved_module,
        is_package_init=is_init,
    )

    own_prefix = f"backend.adapters.{adapter_owner}"
    violations: list[str] = []
    seen: set[str] = set()

    for mod in imported_modules:
        if mod in seen:
            continue
        seen.add(mod)

        if mod.startswith("backend.adapters."):
            parts = mod.split(".")
            if len(parts) >= 3 and parts[2] != adapter_owner:
                violations.append(
                    f"{path}: cross-adapter import {mod!r} forbidden inside {own_prefix}"
                )

    return violations


def _iter_python_files(directory: pathlib.Path) -> list[pathlib.Path]:
    if not directory.exists():
        return []
    return sorted(
        p for p in directory.rglob("*.py") if "__pycache__" not in p.parts
    )


# ---------------------------------------------------------------------------
# Repository-wide architectural boundary enforcement tests
# ---------------------------------------------------------------------------


def test_contracts_pure_stdlib_and_contracts_only() -> None:
    files = _iter_python_files(BACKEND_ROOT / "contracts")
    assert files, "Expected Python modules in backend/contracts/"
    violations: list[str] = []
    for path in files:
        violations.extend(check_pure_core_imports(path))
    assert not violations, "Contract boundary violations:\n" + "\n".join(violations)


def test_domain_pure_stdlib_contracts_and_domain_only() -> None:
    files = _iter_python_files(BACKEND_ROOT / "domain")
    assert files, "Expected Python modules in backend/domain/"
    violations: list[str] = []
    for path in files:
        violations.extend(check_pure_core_imports(path))
    assert not violations, "Domain boundary violations:\n" + "\n".join(violations)


def test_intelligence_evidence_pure_core_only() -> None:
    files = _iter_python_files(BACKEND_ROOT / "intelligence" / "evidence")
    assert files, "Expected Python modules in backend/intelligence/evidence/"
    violations: list[str] = []
    for path in files:
        violations.extend(check_pure_core_imports(path))
    assert not violations, "Evidence core boundary violations:\n" + "\n".join(violations)


def test_intelligence_agent_strict_hexagonal_core_only() -> None:
    files = _iter_python_files(BACKEND_ROOT / "intelligence" / "agent")
    assert files, "Expected Python modules in backend/intelligence/agent/"
    violations: list[str] = []
    for path in files:
        violations.extend(check_pure_core_imports(path))
    assert not violations, "Agent core boundary violations:\n" + "\n".join(violations)


def test_no_cross_owner_adapter_imports() -> None:
    adapters_root = BACKEND_ROOT / "adapters"
    assert adapters_root.exists(), "Expected backend/adapters/ directory"

    checked = 0
    violations: list[str] = []
    for subpkg in ADAPTER_SUBPACKAGES:
        sub_dir = adapters_root / subpkg
        if not sub_dir.exists():
            continue
        for path in _iter_python_files(sub_dir):
            checked += 1
            violations.extend(check_adapter_isolation(path))

    # Also enforce isolation for any additional adapter subpackages (e.g. notification)
    for child in sorted(adapters_root.iterdir()):
        if child.is_dir() and child.name not in ADAPTER_SUBPACKAGES and child.name != "__pycache__":
            for path in _iter_python_files(child):
                checked += 1
                violations.extend(check_adapter_isolation(path))

    assert checked > 0, "Expected at least one adapter Python module under backend/adapters/"
    assert not violations, "Cross-adapter boundary violations:\n" + "\n".join(violations)


def test_no_http_clients_in_pure_core_packages() -> None:
    pure_dirs = (
        BACKEND_ROOT / "contracts",
        BACKEND_ROOT / "domain",
        BACKEND_ROOT / "intelligence",
    )
    violations: list[str] = []
    for directory in pure_dirs:
        for path in _iter_python_files(directory):
            mod_name = _module_name_for_path(path)
            imports = extract_imports(
                path.read_text(encoding="utf-8"),
                current_module=mod_name,
                is_package_init=path.name == "__init__.py",
            )
            for imp in imports:
                if _is_http_client_import(imp):
                    violations.append(f"{path}: forbidden HTTP client import {imp!r}")

    assert not violations, "HTTP client imports found in pure core:\n" + "\n".join(violations)


def test_real_remediation_default_lock_and_incident_command_boundary() -> None:
    # 1. Default WriteExecutionPolicy locks off both write dispatch and real remediation.
    policy = WriteExecutionPolicy()
    assert policy.allow_write_dispatch is False
    assert policy.allow_real_remediation is False

    with pytest.raises(ValueError, match="Real external remediation is disabled"):
        WriteExecutionPolicy(allow_write_dispatch=True, allow_real_remediation=True)

    # 2. AgentLoop and ToolRegistry source must never import Remediation or AuditStore adapters.
    for rel in ("backend/intelligence/agent/loop.py", "backend/intelligence/agent/tools.py"):
        path = REPO_ROOT / rel
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("backend.adapters"), (
                    f"{rel} must not import adapters directly"
                )
                assert not node.module.startswith("backend.application"), (
                    f"{rel} must not import backend.application directly"
                )
                for alias in node.names:
                    assert alias.name not in {"Remediation", "AuditStore"}, (
                        f"{rel} must not bind {alias.name}; all mutations route through IncidentCommand"
                    )

    # 3. Runtime check: AgentDependencies refuses raw non-IncidentCommand mutation handles,
    # and default AgentLoop refuses executable write proposals with zero IncidentCommand writes.
    class _SingleWriteReply:
        def next_step(self, observation, allowed_tools, budget, previous_results, context):
            return RawModelReply(
                raw_text=(
                    '{"action":"tool_call","tool_name":"apply_simulated_action",'
                    '"arguments":{"target":"DestinationRule/ledger-service",'
                    '"args":{"maxConnections":200},"dry_run":true,"idempotency_key":"k-lock"},'
                    '"evidence_refs":["ev-1"],"reasoning_summary":"Attempt write under default lock."}'
                ),
                adapter="test",
                model="test",
            )

    class _CountingCommand:
        def __init__(self) -> None:
            self._inner = InMemoryIncidentCommand()
            self.calls = 0

        def handle(self, command, actor, expected_version, idempotency_key):
            self.calls += 1
            return self._inner.handle(command, actor, expected_version, idempotency_key)

        def incident(self, incident_id):
            return self._inner.incident(incident_id)

    cfg = default_fail_closed_config()
    clock = SimulationClock()
    cmd = _CountingCommand()
    deps = AgentDependencies(
        queries=Queries(
            metrics=InMemoryMetricsQuery(),
            logs=InMemoryLogQuery(),
            traces=InMemoryTraceQuery(),
            changes=InMemoryChangeEvent(),
        ),
        incident_command=cmd,
        clock=clock,
    )
    registry = ToolRegistry(cfg, deps)
    loop = AgentLoop(cfg, _SingleWriteReply(), registry, clock)
    assert loop.write_policy.allow_write_dispatch is False
    assert loop.write_policy.allow_real_remediation is False

    ctx = RunContext(
        run_id="run-lock",
        scope=Scope(environment="prod", service="ledger-service"),
        as_of="2026-12-02T20:05:00Z",
        config_version="v1",
        adapter_profile="fixture",
        correlation_id="corr-lock",
    )
    state = loop.run(
        ObservationDigest(
            run_id="run-lock",
            incident_id="inc-lock",
            step_index=0,
            summary="Synthetic write lock verification",
            evidence_refs=("ev-1",),
        ),
        ToolRuntimeContext(
            run_context=ctx,
            incident_id="inc-lock",
            autonomy_level=AutonomyLevel.L3,
            kill_switch_active=False,
        ),
    )
    assert cmd.calls == 0
    assert state.stop_reason is not None


# ---------------------------------------------------------------------------
# Negative self-tests proving the AST scanner rejects synthetic violations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("synthetic_source", "expected_fragment"),
    [
        ("import fastapi\n", "fastapi"),
        ("from fastapi import FastAPI\n", "fastapi"),
        ("import httpx\n", "httpx"),
        ("import requests\n", "requests"),
        ("import aiohttp\n", "aiohttp"),
        ("import urllib.request\n", "urllib.request"),
        ("from urllib import request\n", "urllib.request"),
        ("import http.client\n", "http.client"),
        ("from http import client\n", "http.client"),
        ("import psycopg\n", "psycopg"),
        ("from backend.application.commands import PlatformIncidentCommand\n", "backend.application"),
        ("from backend.adapters.persistence.memory import MemoryAuditStore\n", "backend.adapters"),
        ("from backend.api.app import app\n", "backend.api"),
        ("from backend.domain.signals.sli import evaluate_sli\n", "backend.domain"),
        ("from backend.intelligence.evidence import correlate\n", "backend.intelligence.evidence"),
        ("from ..evidence import correlate\n", "backend.intelligence.evidence"),
    ],
)
def test_ast_pure_core_checker_rejects_synthetic_agent_violations(
    synthetic_source: str,
    expected_fragment: str,
) -> None:
    fake_path = BACKEND_ROOT / "intelligence" / "agent" / "_synthetic_probe.py"
    violations = check_pure_core_imports(
        fake_path,
        source_override=synthetic_source,
        current_module="backend.intelligence.agent._synthetic_probe",
    )
    assert violations, f"Expected AST checker to reject {synthetic_source!r}"
    assert any(expected_fragment in v for v in violations), (
        f"Expected violation mentioning {expected_fragment!r}, got {violations}"
    )


@pytest.mark.parametrize(
    ("adapter_owner", "synthetic_source", "expected_fragment"),
    [
        (
            "reasoning",
            "from backend.adapters.persistence.authorization import MemoryAuthorization\n",
            "backend.adapters.persistence",
        ),
        (
            "telemetry",
            "import backend.adapters.remediation.gitops\n",
            "backend.adapters.remediation",
        ),
        (
            "remediation",
            "from ..persistence import memory\n",
            "backend.adapters.persistence",
        ),
        (
            "persistence",
            "from ..changes import loader\n",
            "backend.adapters.changes",
        ),
    ],
)
def test_ast_adapter_isolation_rejects_cross_adapter_imports(
    adapter_owner: str,
    synthetic_source: str,
    expected_fragment: str,
) -> None:
    fake_path = BACKEND_ROOT / "adapters" / adapter_owner / "_synthetic_adapter.py"
    violations = check_adapter_isolation(
        fake_path,
        adapter_owner=adapter_owner,
        source_override=synthetic_source,
        current_module=f"backend.adapters.{adapter_owner}._synthetic_adapter",
    )
    assert violations, f"Expected cross-adapter checker to reject {synthetic_source!r}"
    assert any(expected_fragment in v for v in violations), (
        f"Expected violation mentioning {expected_fragment!r}, got {violations}"
    )


def test_ast_pure_core_checker_rejects_domain_and_contract_violations() -> None:
    contract_violations = check_pure_core_imports(
        BACKEND_ROOT / "contracts" / "_synthetic_contract.py",
        source_override="import httpx\nfrom backend.domain.signals import sli\n",
        current_module="backend.contracts._synthetic_contract",
    )
    assert any("httpx" in v for v in contract_violations)
    assert any("backend.domain" in v for v in contract_violations)

    domain_violations = check_pure_core_imports(
        BACKEND_ROOT / "domain" / "signals" / "_synthetic_domain.py",
        source_override="import psycopg\nfrom backend.adapters.telemetry import fixture_loader\n",
        current_module="backend.domain.signals._synthetic_domain",
    )
    assert any("psycopg" in v for v in domain_violations)
    assert any("backend.adapters" in v for v in domain_violations)
