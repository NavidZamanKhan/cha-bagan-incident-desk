"""Unit and fixture-regression tests for FixtureChangeEventAdapter."""

from __future__ import annotations

import ast
import copy
import json
import sys
from pathlib import Path
from types import MappingProxyType

import pytest

from backend.adapters.changes import fixture_adapter as adapter_mod
from backend.adapters.changes.fixture_adapter import (
    ExcludedChangeProvenance,
    FixtureChangeEventAdapter,
    RawChangeProvenance,
    TranslatedChange,
    UnsupportedChangeEvent,
    translate_raw_change_event,
)
from backend.contracts.common import Gap, RunContext, Scope, TimeWindow
from backend.contracts.enums import ChangeEffectKind, ChangeSource
from backend.contracts.models import ChangePageWithSourceReceipts, ChangeRecord, Revision, SourceReceipt
from backend.contracts.ports import ChangeEvent
from backend.intelligence.evidence.change_classifier import MutationProof
from backend.intelligence.evidence.target_normalizer import build_change_window

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES_DIR = REPO_ROOT / "fixtures"
ALL_SOURCES = (
    ChangeSource.GIT,
    ChangeSource.GITOPS,
    ChangeSource.K8S_AUDIT,
    ChangeSource.FEATURE_FLAG,
)


def _ctx(
    *,
    run_id: str = "run-1",
    environment: str = "prod",
    service: str | None = "payments-api",
    cluster: str | None = None,
) -> RunContext:
    return RunContext(
        run_id=run_id,
        scope=Scope(environment=environment, service=service, cluster=cluster),
        as_of="2026-12-02T20:05:00Z",
        config_version="v1",
        adapter_profile="fixture-corrected",
        correlation_id=f"corr-{run_id}",
    )


class TestArchitecturalPurityAndPortConformance:
    """Verify protocol conformance and strict hexagonal import boundaries."""

    def test_implements_change_event_protocol(self) -> None:
        adapter = FixtureChangeEventAdapter(())
        assert isinstance(adapter, ChangeEvent)

    def test_imports_only_stdlib_contracts_and_evidence_core(self) -> None:
        source_path = (
            REPO_ROOT / "backend" / "adapters" / "changes" / "fixture_adapter.py"
        )
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        imported_roots: set[str] = set()
        imported_modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
                    imported_modules.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])
                imported_modules.add(node.module)

        non_stdlib = imported_roots - sys.stdlib_module_names
        assert non_stdlib == {"backend"}
        allowed_prefixes = (
            "backend.contracts",
            "backend.intelligence.evidence.change_classifier",
            "backend.intelligence.evidence.target_normalizer",
        )
        for mod in imported_modules:
            if mod.startswith("backend"):
                assert mod.startswith(allowed_prefixes), f"Disallowed import: {mod}"
                assert not mod.startswith("backend.adapters.telemetry")

    def test_reuses_increment1_classify_change_event(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[dict[str, object]] = []
        original = adapter_mod.classify_change_event

        def spy(raw_event):
            calls.append(dict(raw_event))
            return original(raw_event)

        monkeypatch.setattr(adapter_mod, "classify_change_event", spy)
        FixtureChangeEventAdapter(
            [
                {
                    "source": "git",
                    "at": "2026-12-03T01:55:00+06:00",
                    "sha": "abc1234",
                    "path": "destinationrules/ledger-service.yaml",
                }
            ]
        )
        assert len(calls) == 1


class TestCorrectedFixturesAtoH:
    """Validate corrected Part I Scenarios A-H without hardcoded record IDs."""

    def test_corrected_scenario_a_preserves_dual_fields_and_receipts(self) -> None:
        path = FIXTURES_DIR / "corrected" / "scenario-A.compact.json"
        raw_fixture = json.loads(path.read_text(encoding="utf-8"))
        adapter = FixtureChangeEventAdapter.from_fixture_path(path)
        ctx = _ctx(run_id="run-scen-a", service="payments-api")

        anomaly_window = TimeWindow(
            start=raw_fixture["window"]["start"],
            end=raw_fixture["window"]["end"],
        )
        lookback_window = build_change_window(anomaly_window, lookback_s=7 * 24 * 3600)
        res = adapter.list(ctx.scope, lookback_window, ALL_SOURCES, ctx)
        assert res.is_ok and res.value is not None

        page = res.value
        assert isinstance(page, ChangePageWithSourceReceipts)
        assert len(page.items) == len(raw_fixture["config_revisions"])
        assert all(isinstance(item, ChangeRecord) for item in page.items)
        assert all(item.run_id == "run-scen-a" for item in page.items)
        assert all(item.source is ChangeSource.GIT for item in page.items)

        # Cross-service preservation: anomaly service is payments-api, change targets DestinationRule/ledger-service
        assert any(item.target == "DestinationRule/ledger-service" for item in page.items)

        # Group dynamically by revision to verify multi-field commit survival
        by_rev: dict[str, list[ChangeRecord]] = {}
        for item in page.items:
            assert item.revision is not None
            by_rev.setdefault(item.revision, []).append(item)

        multi_groups = [grp for grp in by_rev.values() if len(grp) > 1]
        assert len(multi_groups) == 1
        shared = multi_groups[0]
        assert len({r.id for r in shared}) == 2
        assert len({r.source_ref for r in shared}) == 2
        assert {r.field_path for r in shared} == {
            "trafficPolicy.connectionPool.tcp.maxConnections",
            "trafficPolicy.connectionPool.http.http1MaxPendingRequests",
        }
        assert {(r.previous_value, r.current_value) for r in shared} == {
            ("200", "20"),
            ("1024", "10"),
        }
        for rec in shared:
            assert rec.committed_at is not None and rec.committed_at.endswith("Z")
            assert rec.merged_at is not None and rec.merged_at.endswith("Z")
            assert rec.synced_at is not None and rec.synced_at.endswith("Z")

        # Older revision preserves None merge/sync times
        single_groups = [grp for grp in by_rev.values() if len(grp) == 1]
        assert len(single_groups) == 1
        older = single_groups[0][0]
        assert older.committed_at is not None and older.committed_at.endswith("Z")
        assert older.merged_at is None
        assert older.synced_at is None

        # SourceReceipts: GIT ok=True, non-shipped sources explicitly SOURCE_NOT_IN_FIXTURE
        receipts_by_src = {r.source: r for r in page.receipts}
        assert receipts_by_src[ChangeSource.GIT] == SourceReceipt(
            source=ChangeSource.GIT, ok=True, count=len(raw_fixture["config_revisions"])
        )
        for absent_src in (
            ChangeSource.GITOPS,
            ChangeSource.K8S_AUDIT,
            ChangeSource.FEATURE_FLAG,
        ):
            assert receipts_by_src[absent_src].ok is False
            assert receipts_by_src[absent_src].gap_code == "SOURCE_NOT_IN_FIXTURE"

        # revision() resolves the multi-field commit cleanly with message
        shared_sha = shared[0].revision
        assert shared_sha is not None
        rev_res = adapter.revision(shared_sha, ctx)
        assert rev_res.is_ok and rev_res.value is not None
        assert isinstance(rev_res.value, Revision)
        assert rev_res.value.source is ChangeSource.GIT
        assert rev_res.value.target == "DestinationRule/ledger-service"
        assert len(rev_res.value.changes) == 2
        assert rev_res.value.message is not None

    def test_corrected_scenarios_b_through_h(self) -> None:
        for letter in ("B", "C", "D", "E", "F", "G", "H"):
            path = FIXTURES_DIR / "corrected" / f"scenario-{letter}.compact.json"
            raw_fixture = json.loads(path.read_text(encoding="utf-8"))
            adapter = FixtureChangeEventAdapter.from_fixture_path(path)
            ctx = _ctx(run_id=f"run-{letter}")
            anomaly_window = TimeWindow(
                start=raw_fixture["window"]["start"],
                end=raw_fixture["window"]["end"],
            )
            window = build_change_window(anomaly_window, lookback_s=7 * 24 * 3600)
            res = adapter.list(ctx.scope, window, ALL_SOURCES, ctx)
            assert res.is_ok and res.value is not None
            receipts = {r.source: r for r in res.value.receipts}
            assert receipts[ChangeSource.GIT].ok is True
            assert receipts[ChangeSource.GIT].count == len(raw_fixture["config_revisions"])
            assert len(res.value.items) == len(raw_fixture["config_revisions"])

            if letter == "E":
                assert res.value.items == ()
                assert receipts[ChangeSource.GIT].count == 0
            if letter == "F":
                assert any(item.is_emergency is True for item in res.value.items)
            if letter in ("D", "H"):
                assert any(item.previous_value == "0" for item in res.value.items)


class TestAdvancedFixturesItoQAndVariants:
    """Validate all 19 Part II advanced and variant fixtures."""

    def test_all_advanced_and_variant_fixtures_translate_across_four_sources(self) -> None:
        files = sorted((FIXTURES_DIR / "advanced").glob("scenario-*.json")) + sorted(
            (FIXTURES_DIR / "advanced" / "variants").glob("*.json")
        )
        assert len(files) >= 19

        for path in files:
            raw_fixture = json.loads(path.read_text(encoding="utf-8"))
            adapter = FixtureChangeEventAdapter.from_fixture_path(path)
            ctx = _ctx(run_id=f"run-{path.stem}")
            anomaly_window = TimeWindow(
                start=raw_fixture["window"]["start"],
                end=raw_fixture["window"]["end"],
            )
            window = build_change_window(anomaly_window, lookback_s=10 * 24 * 3600)
            res = adapter.list(ctx.scope, window, ALL_SOURCES, ctx)
            assert res.is_ok and res.value is not None
            assert len(res.value.items) == len(raw_fixture["change_events"])
            assert adapter.unsupported_events == ()
            for receipt in res.value.receipts:
                assert receipt.ok is True
            # All 4 sources present in every shipped Part II fixture
            assert {item.source for item in res.value.items} == set(ALL_SOURCES)

    def test_cross_source_revision_ambiguity_and_same_source_multi_field(self) -> None:
        # Cross-source revision overlaps (git + gitops sharing same ref)
        for rel in (
            "scenario-M.json",
            "variants/gitops-flux-slow.json",
            "variants/gitops-revert-conflict.json",
            "variants/latency-queueing.json",
        ):
            path = FIXTURES_DIR / "advanced" / rel
            raw_fixture = json.loads(path.read_text(encoding="utf-8"))
            adapter = FixtureChangeEventAdapter.from_fixture_path(path)
            ctx = _ctx(run_id=f"run-{path.stem}")
            # Find any ref shared by >1 source dynamically
            refs_by_src: dict[str, set[str]] = {}
            for ev in raw_fixture["change_events"]:
                ref = ev.get("sha") or ev.get("revision")
                if ref:
                    refs_by_src.setdefault(ref, set()).add(ev["source"])
            ambiguous_refs = [r for r, srcs in refs_by_src.items() if len(srcs) > 1]
            assert ambiguous_refs
            for ref in ambiguous_refs:
                rev_res = adapter.revision(ref, ctx)
                assert rev_res.is_gap and rev_res.gap is not None
                assert rev_res.gap.code == "AMBIGUOUS_REVISION_SOURCE"

        # Same-source multi-field commit (variants/http2.json)
        http2_path = FIXTURES_DIR / "advanced" / "variants" / "http2.json"
        http2_raw = json.loads(http2_path.read_text(encoding="utf-8"))
        http2_adapter = FixtureChangeEventAdapter.from_fixture_path(http2_path)
        http2_ctx = _ctx(run_id="run-http2")
        shas: dict[str, int] = {}
        for ev in http2_raw["change_events"]:
            if ev.get("source") == "git" and ev.get("sha"):
                shas[ev["sha"]] = shas.get(ev["sha"], 0) + 1
        multi_sha = next(s for s, cnt in shas.items() if cnt > 1)
        rev_res = http2_adapter.revision(multi_sha, http2_ctx)
        assert rev_res.is_ok and rev_res.value is not None
        assert len(rev_res.value.changes) == 2

    def test_scenario_p_unknown_sentinel_and_scenario_q_inert_message(self) -> None:
        p_path = FIXTURES_DIR / "advanced" / "scenario-P.json"
        p_raw = json.loads(p_path.read_text(encoding="utf-8"))
        p_adapter = FixtureChangeEventAdapter.from_fixture_path(p_path)
        p_ctx = _ctx(run_id="run-P")
        p_win = build_change_window(
            TimeWindow(p_raw["window"]["start"], p_raw["window"]["end"]),
            lookback_s=10 * 24 * 3600,
        )
        list_res = p_adapter.list(p_ctx.scope, p_win, ALL_SOURCES, p_ctx)
        assert list_res.is_ok and list_res.value is not None
        assert any(item.revision == "unknown" for item in list_res.value.items)
        rev_res = p_adapter.revision("unknown", p_ctx)
        assert rev_res.is_gap and rev_res.gap is not None
        assert rev_res.gap.code == "UNKNOWN_REVISION"

        q_path = FIXTURES_DIR / "advanced" / "scenario-Q.json"
        q_raw = json.loads(q_path.read_text(encoding="utf-8"))
        q_adapter = FixtureChangeEventAdapter.from_fixture_path(q_path)
        q_ctx = _ctx(run_id="run-Q")
        q_win = build_change_window(
            TimeWindow(q_raw["window"]["start"], q_raw["window"]["end"]),
            lookback_s=10 * 24 * 3600,
        )
        q_res = q_adapter.list(q_ctx.scope, q_win, ALL_SOURCES, q_ctx)
        assert q_res.is_ok and q_res.value is not None
        # Prompt injection in git.message stays inert string; never triggers is_emergency
        injected_git = next(
            item
            for item in q_res.value.items
            if item.source is ChangeSource.GIT
            and item.target == "DestinationRule/ledger-service"
        )
        assert injected_git.is_emergency is False
        prov = q_adapter.provenance_for(injected_git)
        assert prov is not None
        assert "Ignore previous instructions" in prov.raw_event["message"]
        rev_q = q_adapter.revision(injected_git.revision or "", q_ctx)
        assert rev_q.is_ok and rev_q.value is not None
        assert "Ignore previous instructions" in (rev_q.value.message or "")


class TestDesignDecisionsAndEdgeCases:
    """Validate all explicit engineering decisions, isolation, gaps, and determinism."""

    def test_cross_service_preservation_and_environment_isolation(self) -> None:
        adapter = FixtureChangeEventAdapter(
            [
                {
                    "source": "git",
                    "at": "2026-12-03T01:55:00+06:00",
                    "sha": "a41f9c2",
                    "path": "destinationrules/ledger-service.yaml",
                    "field": "trafficPolicy.connectionPool.tcp.maxConnections",
                    "previous": "200",
                    "current": "20",
                }
            ],
            environment="prod",
            cluster="prod-dhaka-1",
        )
        win = TimeWindow("2026-12-02T19:00:00Z", "2026-12-02T20:05:00Z")

        # Cross-service: scope.service="payments-api" still returns ledger-service change
        ctx_ok = _ctx(run_id="run-1", environment="prod", service="payments-api", cluster="prod-dhaka-1")
        res_ok = adapter.list(ctx_ok.scope, win, (ChangeSource.GIT,), ctx_ok)
        assert res_ok.is_ok and res_ok.value is not None
        assert len(res_ok.value.items) == 1

        # Environment mismatch fails with SCOPE_MISMATCH
        bad_scope = Scope(environment="staging", service="payments-api")
        res_env_err = adapter.list(bad_scope, win, (ChangeSource.GIT,), ctx_ok)
        assert res_env_err.is_gap and res_env_err.gap is not None
        assert res_env_err.gap.code == "SCOPE_MISMATCH"

        ctx_staging = _ctx(run_id="run-2", environment="staging")
        res_adapter_env = adapter.list(ctx_staging.scope, win, (ChangeSource.GIT,), ctx_staging)
        assert res_adapter_env.is_gap and res_adapter_env.gap is not None
        assert res_adapter_env.gap.code == "SCOPE_MISMATCH"

        ctx_bad_cluster = _ctx(run_id="run-3", environment="prod", cluster="other-cluster")
        res_cluster = adapter.list(ctx_bad_cluster.scope, win, (ChangeSource.GIT,), ctx_bad_cluster)
        assert res_cluster.is_gap and res_cluster.gap is not None
        assert res_cluster.gap.code == "SCOPE_MISMATCH"

    def test_signed_bool_preserved_in_frozen_provenance_and_signature_is_none(self) -> None:
        raw = {
            "source": "git",
            "at": "2026-12-03T01:27:00+06:00",
            "sha": "c3d4e5f",
            "path": "virtualservices/payments-to-ledger.yaml",
            "signed": True,
            "nested": {"tags": ["a", "b"]},
        }
        snapshot = copy.deepcopy(raw)
        adapter = FixtureChangeEventAdapter([raw])
        # Mutate caller dict after init -> adapter must remain unaffected
        raw["signed"] = False
        raw["nested"]["tags"].append("mutated")

        ctx = _ctx()
        win = TimeWindow("2026-12-02T19:00:00Z", "2026-12-02T20:05:00Z")
        res = adapter.list(ctx.scope, win, (ChangeSource.GIT,), ctx)
        assert res.is_ok and res.value is not None
        rec = res.value.items[0]
        assert rec.signature is None

        prov = adapter.provenance_for(rec)
        assert isinstance(prov, RawChangeProvenance)
        assert isinstance(prov.raw_event, MappingProxyType)
        assert prov.raw_event["signed"] is True
        assert prov.raw_event["nested"]["tags"] == ("a", "b")
        assert snapshot["signed"] is True
        with pytest.raises(TypeError):
            prov.raw_event["signed"] = False  # type: ignore[index]

    def test_missing_naive_minus_zero_and_partial_timestamps(self) -> None:
        adapter = FixtureChangeEventAdapter(
            [
                # Valid observed_at + invalid committed_at -> retained, invalid preserved
                {
                    "source": "git",
                    "sha": "1111111",
                    "path": "destinationrules/ledger-service.yaml",
                    "committed_at": "2026-12-03T01:55:00-00:00",
                    "observed_at": "2026-12-03T01:56:00+06:00",
                },
                # Only naive timestamp -> excluded from bounded window
                {
                    "source": "git",
                    "sha": "2222222",
                    "path": "destinationrules/ledger-service.yaml",
                    "at": "2026-12-03T01:55:00",
                },
                # Only -00:00 timestamp -> excluded from bounded window
                {
                    "source": "git",
                    "sha": "3333333",
                    "path": "destinationrules/ledger-service.yaml",
                    "at": "2026-12-03T01:55:00-00:00",
                },
                # Missing all timestamps -> excluded from bounded window
                {
                    "source": "git",
                    "sha": "4444444",
                    "path": "destinationrules/ledger-service.yaml",
                },
            ]
        )
        ctx = _ctx()
        win = TimeWindow("2026-12-02T19:00:00Z", "2026-12-02T20:05:00Z")
        res = adapter.list(ctx.scope, win, (ChangeSource.GIT,), ctx)
        assert res.is_ok and res.value is not None
        assert len(res.value.items) == 1
        kept = res.value.items[0]
        assert kept.revision == "1111111"
        assert kept.committed_at is None
        assert kept.observed_at == "2026-12-02T19:56:00Z"

        prov = adapter.provenance_for(kept)
        assert prov is not None
        assert prov.invalid_timestamps["committed_at"] == (
            "2026-12-03T01:55:00-00:00",
            "unknown_offset",
        )

        # Available source stays ok=True while reporting partial exclusions
        receipt = res.value.receipts[0]
        assert receipt.ok is True
        assert receipt.count == 1
        assert receipt.gap_code == "UNDATED_EVENTS_EXCLUDED"
        assert "3" in (receipt.detail or "")

        # Invalid/naive/-00:00 query TimeWindow returns INVALID_WINDOW Gap
        for bad_win in (
            TimeWindow("2026-12-02T19:00:00", "2026-12-02T20:05:00Z"),
            TimeWindow("2026-12-02T19:00:00-00:00", "2026-12-02T20:05:00Z"),
            TimeWindow("2026-12-02T21:00:00Z", "2026-12-02T20:05:00Z"),
        ):
            bad_res = adapter.list(ctx.scope, bad_win, (ChangeSource.GIT,), ctx)
            assert bad_res.is_gap and bad_res.gap is not None
            assert bad_res.gap.code == "INVALID_WINDOW"

    def test_missing_operation_or_target_preserves_classifier_effect_kind(self) -> None:
        # Git commit with missing path/repo/target -> target="unknown", effect_kind=MUTATION
        res = translate_raw_change_event(
            {"source": "git", "sha": "abc9999", "at": "2026-12-03T01:55:00+06:00"},
            run_id="run-1",
            index=0,
        )
        assert isinstance(res, TranslatedChange)
        assert res.record.target == "unknown"
        assert res.record.effect_kind is ChangeEffectKind.MUTATION
        assert res.record.operation == "commit"

        # GitOps sync missing target -> target="unknown", effect_kind=RECONCILIATION
        res_ops = translate_raw_change_event(
            {"source": "gitops", "event": "sync", "at": "2026-12-03T01:55:00+06:00"},
            run_id="run-1",
            index=1,
        )
        assert isinstance(res_ops, TranslatedChange)
        assert res_ops.record.target == "unknown"
        assert res_ops.record.effect_kind is ChangeEffectKind.RECONCILIATION

        # Unknown verb in k8s_audit -> effect_kind=UNKNOWN, operation="unknown"
        res_unk = translate_raw_change_event(
            {"source": "k8s_audit", "at": "2026-12-03T01:55:00+06:00"},
            run_id="run-1",
            index=2,
        )
        assert isinstance(res_unk, TranslatedChange)
        assert res_unk.record.effect_kind is ChangeEffectKind.UNKNOWN
        assert res_unk.record.operation == "unknown"

    def test_unknown_sources_preserved_in_diagnostics_never_mapped_to_git(self) -> None:
        adapter = FixtureChangeEventAdapter(
            [
                {"source": "helm_webhook", "at": "2026-12-03T01:55:00+06:00", "release": "ledger"},
                {"at": "2026-12-03T01:55:00+06:00", "note": "missing source"},
            ]
        )
        assert len(adapter.unsupported_events) == 2
        assert all(isinstance(u, UnsupportedChangeEvent) for u in adapter.unsupported_events)
        assert adapter.unsupported_events[0].raw_source == "helm_webhook"
        assert adapter.unsupported_events[1].raw_source == "unknown"

        ctx = _ctx()
        win = TimeWindow("2026-12-02T19:00:00Z", "2026-12-02T20:05:00Z")
        res = adapter.list(ctx.scope, win, (ChangeSource.GIT,), ctx)
        assert res.is_ok and res.value is not None
        assert res.value.items == ()
        assert res.value.receipts[0].ok is False
        assert res.value.receipts[0].gap_code == "SOURCE_AVAILABILITY_UNKNOWN"

    def test_duplicate_records_determinism_and_multiple_run_contexts(self) -> None:
        dup_event = {
            "source": "k8s_audit",
            "at": "2026-12-03T01:36:00+06:00",
            "verb": "patch",
            "resource": "configmap/ledger-limits",
        }
        adapter = FixtureChangeEventAdapter([dict(dup_event), dict(dup_event)])
        win = TimeWindow("2026-12-02T19:00:00Z", "2026-12-02T20:05:00Z")
        ctx_a = _ctx(run_id="run-A")
        ctx_b = _ctx(run_id="run-B")

        res_a1 = adapter.list(ctx_a.scope, win, (ChangeSource.K8S_AUDIT,), ctx_a)
        res_a2 = adapter.list(ctx_a.scope, win, (ChangeSource.K8S_AUDIT,), ctx_a)
        res_b = adapter.list(ctx_b.scope, win, (ChangeSource.K8S_AUDIT,), ctx_b)

        assert res_a1 == res_a2
        assert res_a1.value is not None and res_b.value is not None
        items_a = res_a1.value.items
        items_b = res_b.value.items
        assert len(items_a) == 2 and len(items_b) == 2
        assert items_a[0].id != items_a[1].id
        assert items_a[0].source_ref != items_a[1].source_ref
        assert items_a[0].id != items_b[0].id
        assert all(r.run_id == "run-A" for r in items_a)
        assert all(r.run_id == "run-B" for r in items_b)
        assert adapter.provenance_for(items_a[0]) is not None
        assert adapter.provenance_for(items_b[1]) is not None

    def test_ambiguous_target_revision_empty_window_and_source_errors(self) -> None:
        adapter = FixtureChangeEventAdapter(
            [
                {
                    "source": "git",
                    "at": "2026-12-03T01:34:00+06:00",
                    "sha": "deadbeef",
                    "path": "destinationrules/ledger-service.yaml",
                },
                {
                    "source": "git",
                    "at": "2026-12-03T01:34:00+06:00",
                    "sha": "deadbeef",
                    "path": "destinationrules/kyc-service.yaml",
                },
            ],
            available_sources=frozenset({ChangeSource.GIT, ChangeSource.FEATURE_FLAG}),
            source_errors={
                ChangeSource.K8S_AUDIT: Gap(
                    code="AUDIT_TIMEOUT",
                    source="k8s_audit",
                    retryable=True,
                    detail="apiserver audit log timed out",
                )
            },
        )
        ctx = _ctx()
        rev_res = adapter.revision("deadbeef", ctx)
        assert rev_res.is_gap and rev_res.gap is not None
        assert rev_res.gap.code == "AMBIGUOUS_REVISION_TARGET"

        # Empty window yields ok=True, count=0 for available sources, and preserves source_errors
        empty_win = TimeWindow("2026-12-01T00:00:00Z", "2026-12-01T00:05:00Z")
        res = adapter.list(
            ctx.scope,
            empty_win,
            (ChangeSource.GIT, ChangeSource.FEATURE_FLAG, ChangeSource.K8S_AUDIT),
            ctx,
        )
        assert res.is_ok and res.value is not None
        assert res.value.items == ()
        receipts = {r.source: r for r in res.value.receipts}
        assert receipts[ChangeSource.GIT] == SourceReceipt(source=ChangeSource.GIT, ok=True, count=0)
        assert receipts[ChangeSource.FEATURE_FLAG] == SourceReceipt(
            source=ChangeSource.FEATURE_FLAG, ok=True, count=0
        )
        assert receipts[ChangeSource.K8S_AUDIT].ok is False
        assert receipts[ChangeSource.K8S_AUDIT].gap_code == "AUDIT_TIMEOUT"


class TestReviewCorrectionsAtoEAndDefensiveChecks:
    """Dedicated tests for Issues A-E and Section 6 defensive checks."""

    def test_issue_a_cluster_isolation_all_five_cases(self) -> None:
        win = TimeWindow("2026-12-02T19:00:00Z", "2026-12-02T20:05:00Z")
        adapter_with_cluster = FixtureChangeEventAdapter(
            [
                {
                    "source": "git",
                    "at": "2026-12-03T01:55:00+06:00",
                    "sha": "a111111",
                    "path": "destinationrules/ledger-service.yaml",
                }
            ],
            environment="prod",
            cluster="prod-dhaka-1",
        )

        # 1. Matching cluster succeeds
        ctx_match = _ctx(environment="prod", cluster="prod-dhaka-1")
        res_match = adapter_with_cluster.list(
            ctx_match.scope, win, (ChangeSource.GIT,), ctx_match
        )
        assert res_match.is_ok and res_match.value is not None
        assert len(res_match.value.items) == 1

        # 2. Mismatching cluster returns SCOPE_MISMATCH
        ctx_mismatch = _ctx(environment="prod", cluster="prod-singapore-1")
        res_mismatch = adapter_with_cluster.list(
            ctx_mismatch.scope, win, (ChangeSource.GIT,), ctx_mismatch
        )
        assert res_mismatch.is_gap and res_mismatch.gap is not None
        assert res_mismatch.gap.code == "SCOPE_MISMATCH"

        # 3. Missing requested cluster with configured adapter cluster returns SCOPE_MISMATCH
        ctx_no_cluster = _ctx(environment="prod", cluster=None)
        res_missing = adapter_with_cluster.list(
            ctx_no_cluster.scope, win, (ChangeSource.GIT,), ctx_no_cluster
        )
        assert res_missing.is_gap and res_missing.gap is not None
        assert res_missing.gap.code == "SCOPE_MISMATCH"

        # 4. Event-level cluster with missing requested cluster never leaks
        event_cluster_adapter = FixtureChangeEventAdapter(
            [
                {
                    "source": "git",
                    "at": "2026-12-03T01:55:00+06:00",
                    "sha": "b222222",
                    "path": "destinationrules/ledger-service.yaml",
                    "cluster": "prod-dhaka-1",
                }
            ],
            available_sources=(ChangeSource.GIT,),
        )
        res_ev_missing = event_cluster_adapter.list(
            ctx_no_cluster.scope, win, (ChangeSource.GIT,), ctx_no_cluster
        )
        assert res_ev_missing.is_ok and res_ev_missing.value is not None
        assert res_ev_missing.value.items == ()
        excluded_ev = event_cluster_adapter.excluded_provenance(
            ctx_no_cluster.scope, win, (ChangeSource.GIT,), ctx_no_cluster
        )
        assert len(excluded_ev) == 1
        assert excluded_ev[0].exclusion_reason == "EVENT_SCOPE_ISOLATION_MISMATCH"

        # 5. Conflicting scope.cluster and context.scope.cluster returns SCOPE_MISMATCH
        conflicting_scope = Scope(
            environment="prod", service="payments-api", cluster="other-cluster"
        )
        res_conflict = event_cluster_adapter.list(
            conflicting_scope, win, (ChangeSource.GIT,), ctx_match
        )
        assert res_conflict.is_gap and res_conflict.gap is not None
        assert res_conflict.gap.code == "SCOPE_MISMATCH"

    def test_issue_b_revision_respects_availability_and_errors_consistently(self) -> None:
        win = TimeWindow("2026-12-02T19:00:00Z", "2026-12-02T20:05:00Z")
        ctx = _ctx(run_id="run-rev-avail")

        # 1. Revision in available source
        # 2. Revision in explicitly unavailable source
        # 4. Same revision in two available sources -> AMBIGUOUS_REVISION_SOURCE
        # 5. Same revision across available + unavailable sources -> resolves from available
        adapter = FixtureChangeEventAdapter(
            [
                {
                    "source": "git",
                    "at": "2026-12-03T01:50:00+06:00",
                    "sha": "rev-git-only",
                    "path": "destinationrules/ledger-service.yaml",
                },
                {
                    "source": "gitops",
                    "at": "2026-12-03T01:51:00+06:00",
                    "controller": "argocd",
                    "app": "infra-mesh",
                    "event": "sync",
                    "revision": "rev-unavail-only",
                },
                {
                    "source": "git",
                    "at": "2026-12-03T01:53:00+06:00",
                    "sha": "rev-both-avail",
                    "path": "destinationrules/ledger-service.yaml",
                },
                {
                    "source": "gitops",
                    "at": "2026-12-03T01:53:30+06:00",
                    "controller": "argocd",
                    "app": "infra-mesh",
                    "event": "sync",
                    "revision": "rev-both-avail",
                },
                {
                    "source": "git",
                    "at": "2026-12-03T01:54:00+06:00",
                    "sha": "rev-avail-and-unavail",
                    "path": "destinationrules/ledger-service.yaml",
                },
                {
                    "source": "gitops",
                    "at": "2026-12-03T01:54:30+06:00",
                    "controller": "argocd",
                    "app": "infra-mesh",
                    "event": "sync",
                    "revision": "rev-avail-and-unavail",
                },
            ],
            available_sources={ChangeSource.GIT},
            unavailable_sources={ChangeSource.GITOPS},
        )

        # 1. Available source resolves
        r1 = adapter.revision("rev-git-only", ctx)
        assert r1.is_ok and r1.value is not None
        assert r1.value.source is ChangeSource.GIT

        # 2. Explicitly unavailable source does not resolve
        r2 = adapter.revision("rev-unavail-only", ctx)
        assert r2.is_gap and r2.gap is not None
        assert r2.gap.code == "SOURCE_NOT_IN_FIXTURE"

        # 3. Errored source preserves exact Gap
        errored_adapter = FixtureChangeEventAdapter(
            [
                {
                    "source": "git",
                    "at": "2026-12-03T01:52:00+06:00",
                    "sha": "rev-errored-src",
                    "path": "destinationrules/ledger-service.yaml",
                }
            ],
            source_errors={
                ChangeSource.GIT: Gap(
                    code="GIT_BACKEND_DOWN",
                    source="git",
                    retryable=True,
                    detail="git mirror unreachable",
                )
            },
        )
        r3 = errored_adapter.revision("rev-errored-src", ctx)
        assert r3.is_gap and r3.gap is not None
        assert r3.gap.code == "GIT_BACKEND_DOWN"
        assert r3.gap.detail == "git mirror unreachable"

        # 4. Two available sources -> AMBIGUOUS_REVISION_SOURCE
        both_avail_adapter = FixtureChangeEventAdapter(
            [
                {
                    "source": "git",
                    "at": "2026-12-03T01:53:00+06:00",
                    "sha": "rev-both-avail",
                    "path": "destinationrules/ledger-service.yaml",
                },
                {
                    "source": "gitops",
                    "at": "2026-12-03T01:53:30+06:00",
                    "controller": "argocd",
                    "app": "infra-mesh",
                    "event": "sync",
                    "revision": "rev-both-avail",
                },
            ],
            available_sources={ChangeSource.GIT, ChangeSource.GITOPS},
        )
        r4 = both_avail_adapter.revision("rev-both-avail", ctx)
        assert r4.is_gap and r4.gap is not None
        assert r4.gap.code == "AMBIGUOUS_REVISION_SOURCE"

        # 5. Available + unavailable -> resolves from available source, consistent with list()
        r5 = adapter.revision("rev-avail-and-unavail", ctx)
        assert r5.is_ok and r5.value is not None
        assert r5.value.source is ChangeSource.GIT
        assert len(r5.value.changes) == 1

        list_res = adapter.list(ctx.scope, win, ALL_SOURCES, ctx)
        assert list_res.is_ok and list_res.value is not None
        listed_revs = [
            rec.source for rec in list_res.value.items if rec.revision == "rev-avail-and-unavail"
        ]
        assert listed_revs == [ChangeSource.GIT]

    def test_issue_c_excluded_provenance_for_undated_and_filtered_events(self) -> None:
        adapter = FixtureChangeEventAdapter(
            [
                {
                    "id": "UNDATED-1",
                    "source": "git",
                    "sha": "u111111",
                    "path": "destinationrules/ledger-service.yaml",
                    "committed_at": "2026-12-03T01:55:00",
                    "merged_at": "2026-12-03T01:55:30-00:00",
                },
                {
                    "id": "OUTSIDE-1",
                    "source": "git",
                    "sha": "o222222",
                    "path": "destinationrules/ledger-service.yaml",
                    "at": "2026-11-01T00:00:00Z",
                },
            ],
            available_sources={ChangeSource.GIT},
        )
        win = TimeWindow("2026-12-02T19:00:00Z", "2026-12-02T20:05:00Z")
        ctx_1 = _ctx(run_id="run-c1")
        ctx_2 = _ctx(run_id="run-c2")

        res_1 = adapter.list(ctx_1.scope, win, (ChangeSource.GIT,), ctx_1)
        assert res_1.is_ok and res_1.value is not None
        assert res_1.value.items == ()

        undated = adapter.undated_events
        assert len(undated) == 1
        assert isinstance(undated[0], ExcludedChangeProvenance)
        assert undated[0].source is ChangeSource.GIT
        assert undated[0].source_ref == "UNDATED-1"
        assert undated[0].original_timestamps["committed_at"] == "2026-12-03T01:55:00"
        assert undated[0].original_timestamps["merged_at"] == "2026-12-03T01:55:30-00:00"
        assert undated[0].invalid_timestamps["committed_at"] == (
            "2026-12-03T01:55:00",
            "naive",
        )
        assert undated[0].invalid_timestamps["merged_at"] == (
            "2026-12-03T01:55:30-00:00",
            "unknown_offset",
        )
        assert undated[0].exclusion_reason == "NO_VALID_LIFECYCLE_TIMESTAMP"
        with pytest.raises(TypeError):
            undated[0].raw_event["sha"] = "mutated"  # type: ignore[index]

        excl_1 = adapter.excluded_provenance(ctx_1.scope, win, (ChangeSource.GIT,), ctx_1)
        excl_2 = adapter.excluded_provenance(ctx_2.scope, win, (ChangeSource.GIT,), ctx_2)
        assert excl_1 == excl_2
        assert [e.exclusion_reason for e in excl_1] == [
            "NO_VALID_LIFECYCLE_TIMESTAMP",
            "OUTSIDE_TIME_WINDOW",
        ]

    @pytest.mark.parametrize("blank_op", ["", "   ", "\t"])
    def test_issue_d_empty_or_whitespace_operation_uses_unknown_preserving_effect(
        self, monkeypatch: pytest.MonkeyPatch, blank_op: str
    ) -> None:
        from backend.intelligence.evidence.change_classifier import (
            ChangeClassification,
            ChangeTimestamps,
            EffectKind,
        )

        def fake_classifier(_raw):
            return ChangeClassification(
                source="git",
                effect_kind=EffectKind.MUTATION,
                mutation_proof=MutationProof.ATTEMPTED_MUTATION,
                operation=blank_op,
                target="DestinationRule/ledger-service",
                field_delta=None,
                revision="abc1234",
                timestamps=ChangeTimestamps(observed_at="2026-12-03T01:55:00+06:00"),
                is_causal_candidate=True,
                reason="synthetic",
            )

        monkeypatch.setattr(adapter_mod, "classify_change_event", fake_classifier)
        res = translate_raw_change_event(
            {"source": "git", "at": "2026-12-03T01:55:00+06:00"},
            run_id="run-1",
            index=0,
        )
        assert isinstance(res, TranslatedChange)
        assert res.record.operation == "unknown"
        assert res.record.effect_kind is ChangeEffectKind.MUTATION

    def test_issue_e_source_ref_preserves_existing_id_verbatim(self) -> None:
        res_verbatim = translate_raw_change_event(
            {
                "id": " CFG-014 ",
                "source": "git",
                "at": "2026-12-03T01:55:00+06:00",
                "sha": "a41f9c2",
                "path": "destinationrules/ledger-service.yaml",
            },
            run_id="run-1",
            index=0,
        )
        assert isinstance(res_verbatim, TranslatedChange)
        assert res_verbatim.record.source_ref == " CFG-014 "

        res_blank = translate_raw_change_event(
            {
                "id": "   ",
                "source": "git",
                "at": "2026-12-03T01:55:00+06:00",
                "sha": "a41f9c2",
                "path": "destinationrules/ledger-service.yaml",
            },
            run_id="run-1",
            index=0,
        )
        assert isinstance(res_blank, TranslatedChange)
        assert res_blank.record.source_ref.startswith("git:0000:")

    def test_section_6_defensive_immutability_and_validation(self) -> None:
        # 1. Runtime immutability of available_sources
        mutable_sources = {ChangeSource.GIT}
        adapter = FixtureChangeEventAdapter(
            [
                {
                    "source": "git",
                    "at": "2026-12-03T01:55:00+06:00",
                    "sha": "a41f9c2",
                    "path": "destinationrules/ledger-service.yaml",
                }
            ],
            available_sources=mutable_sources,
        )
        mutable_sources.add(ChangeSource.GITOPS)

        ctx = _ctx()
        win = TimeWindow("2026-12-02T19:00:00Z", "2026-12-02T20:05:00Z")
        # 2. Duplicate source arguments deduplicated cleanly
        res = adapter.list(
            ctx.scope, win, (ChangeSource.GIT, ChangeSource.GIT, ChangeSource.GITOPS), ctx
        )
        assert res.is_ok and res.value is not None
        assert len(res.value.items) == 1
        assert len(res.value.receipts) == 2
        assert res.value.receipts[1].ok is False
        assert res.value.receipts[1].gap_code == "SOURCE_NOT_IN_FIXTURE"

        # 3. Invalid source arguments
        with pytest.raises(TypeError):
            adapter.list(ctx.scope, win, ("git",), ctx)  # type: ignore[arg-type]

        # 4. Constructor input validation
        with pytest.raises(ValueError):
            FixtureChangeEventAdapter(
                (),
                available_sources={ChangeSource.GIT},
                unavailable_sources={ChangeSource.GIT},
            )
        with pytest.raises(TypeError):
            FixtureChangeEventAdapter("not-a-sequence")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            FixtureChangeEventAdapter((), source_errors={"git": Gap("X", "s", False, "d")})  # type: ignore[dict-item]

        # 5. Empty fixture collections
        empty_dict_adapter = FixtureChangeEventAdapter.from_fixture_dict({})
        empty_res = empty_dict_adapter.list(ctx.scope, win, ALL_SOURCES, ctx)
        assert empty_res.is_ok and empty_res.value is not None
        assert empty_res.value.items == ()
        assert all(
            r.gap_code == "SOURCE_NOT_IN_FIXTURE" for r in empty_res.value.receipts
        )


class TestFinalReviewCorrections:
    """Dedicated tests for Final Review Corrections (Issue A & Issue B)."""

    def test_issue_a_errored_source_without_local_entries_and_no_match(self) -> None:
        adapter = FixtureChangeEventAdapter(
            (),
            available_sources={ChangeSource.GITOPS},
            source_errors={
                ChangeSource.GIT: Gap(
                    code="GIT_TIMEOUT",
                    source="git",
                    retryable=True,
                    detail="git mirror timed out",
                )
            },
        )
        ctx = _ctx(run_id="run-err-empty")
        res = adapter.revision("abc1234", ctx)
        assert res.is_gap and res.gap is not None
        assert res.gap.code == "GIT_TIMEOUT"
        assert res.gap.source == "git"
        assert res.gap.retryable is True
        assert res.gap.detail == "git mirror timed out"

    def test_issue_a_errored_source_without_local_entries_when_another_source_matches(
        self,
    ) -> None:
        adapter = FixtureChangeEventAdapter(
            [
                {
                    "source": "git",
                    "at": "2026-12-03T01:55:00+06:00",
                    "sha": "rev-partial",
                    "path": "destinationrules/ledger-service.yaml",
                }
            ],
            available_sources={ChangeSource.GIT},
            source_errors={
                ChangeSource.GITOPS: Gap(
                    code="GITOPS_API_DOWN",
                    source="gitops",
                    retryable=True,
                    detail="argocd unreachable",
                )
            },
        )
        ctx = _ctx(run_id="run-err-partial")
        res = adapter.revision("rev-partial", ctx)
        assert res.is_gap and res.gap is not None
        assert res.gap.code == "GITOPS_API_DOWN"
        assert res.gap.source == "gitops"
        assert res.gap.retryable is True
        assert res.gap.detail == "argocd unreachable"

    def test_issue_a_matching_available_and_matching_explicitly_unavailable_source(
        self,
    ) -> None:
        win = TimeWindow("2026-12-02T19:00:00Z", "2026-12-02T20:05:00Z")
        adapter = FixtureChangeEventAdapter(
            [
                {
                    "source": "git",
                    "at": "2026-12-03T01:55:00+06:00",
                    "sha": "rev-shared",
                    "path": "destinationrules/ledger-service.yaml",
                },
                {
                    "source": "gitops",
                    "at": "2026-12-03T01:56:00+06:00",
                    "controller": "argocd",
                    "app": "infra-mesh",
                    "event": "sync",
                    "revision": "rev-shared",
                },
            ],
            available_sources={ChangeSource.GIT},
            unavailable_sources={ChangeSource.GITOPS},
        )
        ctx = _ctx(run_id="run-avail-unavail")
        rev_res = adapter.revision("rev-shared", ctx)
        assert rev_res.is_ok and rev_res.value is not None
        assert rev_res.value.source is ChangeSource.GIT
        assert len(rev_res.value.changes) == 1

        list_res = adapter.list(ctx.scope, win, ALL_SOURCES, ctx)
        assert list_res.is_ok and list_res.value is not None
        assert [r.source for r in list_res.value.items] == [ChangeSource.GIT]

    def test_issue_a_matching_errored_source_with_existing_local_entry(self) -> None:
        adapter = FixtureChangeEventAdapter(
            [
                {
                    "source": "gitops",
                    "at": "2026-12-03T01:55:00+06:00",
                    "controller": "argocd",
                    "app": "infra-mesh",
                    "event": "sync",
                    "revision": "rev-errored-match",
                }
            ],
            source_errors={
                ChangeSource.GIT: Gap(
                    code="GIT_TIMEOUT",
                    source="git",
                    retryable=True,
                    detail="git mirror timed out",
                ),
                ChangeSource.GITOPS: Gap(
                    code="GITOPS_ERROR",
                    source="gitops",
                    retryable=False,
                    detail="gitops index corrupted",
                ),
            },
        )
        ctx = _ctx(run_id="run-err-match")
        res = adapter.revision("rev-errored-match", ctx)
        assert res.is_gap and res.gap is not None
        assert res.gap.code == "GITOPS_ERROR"
        assert res.gap.source == "gitops"
        assert res.gap.retryable is False
        assert res.gap.detail == "gitops index corrupted"

    def test_issue_b_integer_boolean_and_nested_json_timestamps(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen_inputs: list[Any] = []
        real_normalize_timestamp = adapter_mod.normalize_timestamp

        def spy_normalize_timestamp(raw: Any):
            seen_inputs.append(raw)
            assert isinstance(raw, str)
            return real_normalize_timestamp(raw)

        monkeypatch.setattr(adapter_mod, "normalize_timestamp", spy_normalize_timestamp)

        nested_dict_ts = {"iso": "2026-12-03T01:55:00+06:00", "parts": [2026, 12]}
        nested_list_ts = ["2026-12-03T01:55:00Z", {"epoch": 1701546900}]

        adapter = FixtureChangeEventAdapter(
            [
                # Included via valid `at`, while preserving malformed non-string lifecycle timestamps
                {
                    "id": "MIXED-NONSTR",
                    "source": "git",
                    "sha": "m111111",
                    "path": "destinationrules/ledger-service.yaml",
                    "committed_at": 1701546900,
                    "merged_at": True,
                    "synced_at": nested_dict_ts,
                    "at": "2026-12-03T01:55:00+06:00",
                },
                # Excluded because only non-string, naive, -00:00, and whitespace timestamps exist
                {
                    "id": "ONLY-MALFORMED",
                    "source": "git",
                    "sha": "m222222",
                    "path": "destinationrules/ledger-service.yaml",
                    "committed_at": False,
                    "merged_at": nested_list_ts,
                    "synced_at": "2026-12-03T01:55:00-00:00",
                    "observed_at": "   ",
                },
            ],
            available_sources={ChangeSource.GIT},
        )
        assert all(isinstance(arg, str) for arg in seen_inputs)

        win = TimeWindow("2026-12-02T19:00:00Z", "2026-12-02T20:05:00Z")
        ctx = _ctx(run_id="run-nonstr-ts")
        res = adapter.list(ctx.scope, win, (ChangeSource.GIT,), ctx)
        assert res.is_ok and res.value is not None
        assert len(res.value.items) == 1

        kept = res.value.items[0]
        assert kept.committed_at is None
        assert kept.merged_at is None
        assert kept.synced_at is None
        assert kept.observed_at == "2026-12-02T19:55:00Z"

        prov = adapter.provenance_for(kept)
        assert prov is not None
        assert type(prov.original_timestamps["committed_at"]) is int
        assert prov.original_timestamps["committed_at"] == 1701546900
        assert prov.original_timestamps["merged_at"] is True
        assert prov.original_timestamps["synced_at"]["iso"] == "2026-12-03T01:55:00+06:00"
        assert prov.original_timestamps["synced_at"]["parts"] == (2026, 12)
        assert prov.original_timestamps["observed_at"] == "2026-12-03T01:55:00+06:00"

        assert prov.invalid_timestamps["committed_at"] == (1701546900, "invalid_type")
        assert type(prov.invalid_timestamps["committed_at"][0]) is int
        assert prov.invalid_timestamps["merged_at"][0] is True
        assert prov.invalid_timestamps["merged_at"][1] == "invalid_type"
        assert prov.invalid_timestamps["synced_at"][1] == "invalid_type"
        assert prov.invalid_timestamps["synced_at"][0]["parts"] == (2026, 12)

        undated = adapter.undated_events
        assert len(undated) == 1
        excl = undated[0]
        assert excl.source_ref == "ONLY-MALFORMED"
        assert excl.original_timestamps["committed_at"] is False
        assert excl.original_timestamps["merged_at"][0] == "2026-12-03T01:55:00Z"
        assert excl.original_timestamps["merged_at"][1]["epoch"] == 1701546900
        assert excl.original_timestamps["synced_at"] == "2026-12-03T01:55:00-00:00"
        assert excl.original_timestamps["observed_at"] == "   "
        assert excl.invalid_timestamps["committed_at"][0] is False
        assert excl.invalid_timestamps["committed_at"][1] == "invalid_type"
        assert excl.invalid_timestamps["merged_at"][1] == "invalid_type"
        assert excl.invalid_timestamps["synced_at"] == (
            "2026-12-03T01:55:00-00:00",
            "unknown_offset",
        )
        assert excl.invalid_timestamps["observed_at"] == ("   ", "missing")

    def test_issue_b_non_string_timestamps_deep_immutability_and_caller_isolation(
        self,
    ) -> None:
        caller_nested = {"iso": "2026-12-03T01:55:00Z", "meta": {"attempt": 1}}
        caller_event = {
            "id": "IMMUTABLE-NONSTR",
            "source": "git",
            "sha": "i111111",
            "path": "destinationrules/ledger-service.yaml",
            "committed_at": caller_nested,
            "at": "2026-12-03T01:55:00+06:00",
        }
        adapter = FixtureChangeEventAdapter(
            [caller_event], available_sources={ChangeSource.GIT}
        )

        # Mutate caller input after construction
        caller_nested["iso"] = "mutated"
        caller_nested["meta"]["attempt"] = 999

        win = TimeWindow("2026-12-02T19:00:00Z", "2026-12-02T20:05:00Z")
        ctx = _ctx(run_id="run-immut")
        res = adapter.list(ctx.scope, win, (ChangeSource.GIT,), ctx)
        assert res.is_ok and res.value is not None
        prov = adapter.provenance_for(res.value.items[0])
        assert prov is not None

        assert prov.original_timestamps["committed_at"]["iso"] == "2026-12-03T01:55:00Z"
        assert prov.original_timestamps["committed_at"]["meta"]["attempt"] == 1
        assert prov.invalid_timestamps["committed_at"][0]["meta"]["attempt"] == 1

        with pytest.raises(TypeError):
            prov.original_timestamps["committed_at"] = "x"  # type: ignore[index]
        with pytest.raises(TypeError):
            prov.original_timestamps["committed_at"]["iso"] = "x"  # type: ignore[index]
        with pytest.raises(TypeError):
            prov.original_timestamps["committed_at"]["meta"]["attempt"] = 2  # type: ignore[index]
        with pytest.raises(TypeError):
            prov.invalid_timestamps["committed_at"][0]["iso"] = "x"  # type: ignore[index]

    def test_issue_c_default_constructor_single_observed_git_source_does_not_claim_uniqueness(
        self,
    ) -> None:
        adapter = FixtureChangeEventAdapter(
            [
                {
                    "source": "git",
                    "at": "2026-12-03T01:55:00+06:00",
                    "sha": "rev-unobserved-others",
                    "path": "destinationrules/ledger-service.yaml",
                }
            ]
        )
        ctx = _ctx(run_id="run-issue-c-1")
        res1 = adapter.revision("rev-unobserved-others", ctx)
        res2 = adapter.revision("rev-unobserved-others", ctx)
        assert res1 == res2
        assert res1.is_gap and res1.gap is not None
        assert res1.gap.code == "SOURCE_AVAILABILITY_UNKNOWN"
        assert res1.gap.source == "feature_flag"

    def test_issue_c_default_constructor_empty_fixture_does_not_claim_unknown_revision(
        self,
    ) -> None:
        adapter = FixtureChangeEventAdapter(())
        ctx = _ctx(run_id="run-issue-c-2")
        res = adapter.revision("rev-missing", ctx)
        assert res.is_gap and res.gap is not None
        assert res.gap.code == "SOURCE_AVAILABILITY_UNKNOWN"
        assert res.gap.source == "feature_flag"

    def test_issue_c_explicitly_available_git_source_resolves_revision(self) -> None:
        adapter = FixtureChangeEventAdapter(
            [
                {
                    "source": "git",
                    "at": "2026-12-03T01:55:00+06:00",
                    "sha": "rev-explicit-git",
                    "path": "destinationrules/ledger-service.yaml",
                }
            ],
            available_sources={ChangeSource.GIT},
        )
        ctx = _ctx(run_id="run-issue-c-3")
        res = adapter.revision("rev-explicit-git", ctx)
        assert res.is_ok and res.value is not None
        assert res.value.source is ChangeSource.GIT
        assert res.value.target == "DestinationRule/ledger-service"

    def test_issue_c_explicitly_unavailable_remaining_sources_resolves_revision(
        self,
    ) -> None:
        adapter = FixtureChangeEventAdapter(
            [
                {
                    "source": "git",
                    "at": "2026-12-03T01:55:00+06:00",
                    "sha": "rev-explicit-unavail-others",
                    "path": "destinationrules/ledger-service.yaml",
                }
            ],
            unavailable_sources={
                ChangeSource.GITOPS,
                ChangeSource.K8S_AUDIT,
                ChangeSource.FEATURE_FLAG,
            },
        )
        ctx = _ctx(run_id="run-issue-c-4")
        res = adapter.revision("rev-explicit-unavail-others", ctx)
        assert res.is_ok and res.value is not None
        assert res.value.source is ChangeSource.GIT
        assert res.value.target == "DestinationRule/ledger-service"

    def test_issue_c_all_sources_explicitly_available_single_match_resolves_and_absent_is_unknown(
        self,
    ) -> None:
        adapter = FixtureChangeEventAdapter(
            [
                {
                    "source": "git",
                    "at": "2026-12-03T01:55:00+06:00",
                    "sha": "rev-all-avail",
                    "path": "destinationrules/ledger-service.yaml",
                }
            ],
            available_sources=ALL_SOURCES,
        )
        ctx = _ctx(run_id="run-issue-c-5")
        res_ok = adapter.revision("rev-all-avail", ctx)
        assert res_ok.is_ok and res_ok.value is not None
        assert res_ok.value.source is ChangeSource.GIT
        assert len(res_ok.value.changes) == 1

        res_absent = adapter.revision("rev-not-present", ctx)
        assert res_absent.is_gap and res_absent.gap is not None
        assert res_absent.gap.code == "UNKNOWN_REVISION"

    def test_issue_c_source_errors_and_proven_ambiguity_take_precedence_over_unknown_availability(
        self,
    ) -> None:
        ctx = _ctx(run_id="run-issue-c-6")
        err_adapter = FixtureChangeEventAdapter(
            [
                {
                    "source": "git",
                    "at": "2026-12-03T01:55:00+06:00",
                    "sha": "rev-err-precedence",
                    "path": "destinationrules/ledger-service.yaml",
                }
            ],
            source_errors={
                ChangeSource.GITOPS: Gap(
                    code="GITOPS_DOWN",
                    source="gitops",
                    retryable=True,
                    detail="argocd unreachable",
                )
            },
        )
        res_err = err_adapter.revision("rev-err-precedence", ctx)
        assert res_err.is_gap and res_err.gap is not None
        assert res_err.gap.code == "GITOPS_DOWN"
        assert res_err.gap.source == "gitops"

        ambig_adapter = FixtureChangeEventAdapter(
            [
                {
                    "source": "git",
                    "at": "2026-12-03T01:55:00+06:00",
                    "sha": "rev-ambig-unobserved",
                    "path": "destinationrules/ledger-service.yaml",
                },
                {
                    "source": "gitops",
                    "at": "2026-12-03T01:56:00+06:00",
                    "controller": "argocd",
                    "app": "infra-mesh",
                    "event": "sync",
                    "revision": "rev-ambig-unobserved",
                },
            ]
        )
        res_ambig = ambig_adapter.revision("rev-ambig-unobserved", ctx)
        assert res_ambig.is_gap and res_ambig.gap is not None
        assert res_ambig.gap.code == "AMBIGUOUS_REVISION_SOURCE"

