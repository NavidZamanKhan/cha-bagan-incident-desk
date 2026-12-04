"""Unit and fixture-regression tests for deterministic change-event classification."""

from __future__ import annotations

import ast
import copy
import json
import sys
from pathlib import Path

import pytest

from backend.intelligence.evidence.change_classifier import (
    ChangeClassification,
    EffectKind,
    MutationProof,
    classify_change_event,
    classify_change_events,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES_DIR = REPO_ROOT / "fixtures"


class TestArchitecturalPurity:
    """Ensure core evidence classifier uses Python stdlib only."""

    def test_change_classifier_imports_only_stdlib(self) -> None:
        source_path = (
            REPO_ROOT / "backend" / "intelligence" / "evidence" / "change_classifier.py"
        )
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])

        non_stdlib = imported - sys.stdlib_module_names
        assert non_stdlib == set(), f"Unexpected non-stdlib imports: {non_stdlib}"


class TestKubernetesAuditClassification:
    """Validate read-only vs mutation vs unknown k8s audit classification."""

    @pytest.mark.parametrize("verb", ["get", "list", "watch", "GET", "List", "WATCH"])
    def test_read_only_verbs_excluded_from_causal_candidates(self, verb: str) -> None:
        result = classify_change_event(
            {
                "source": "k8s_audit",
                "at": "2026-12-02T16:05:00+06:00",
                "verb": verb,
                "resource": "configmap/payments-feature-config",
                "user": "system:serviceaccount:payments:payments-api",
            }
        )
        assert result.source == "k8s_audit"
        assert result.effect_kind is EffectKind.READ_ONLY
        assert result.mutation_proof is MutationProof.READ_ONLY
        assert result.operation == verb.lower()
        assert result.target == "configmap/payments-feature-config"
        assert result.field_delta is None
        assert result.is_causal_candidate is False
        assert result.timestamps.observed_at == "2026-12-02T16:05:00+06:00"

    @pytest.mark.parametrize("verb", ["patch", "update", "create", "delete"])
    def test_mutation_with_proven_field_delta(self, verb: str) -> None:
        result = classify_change_event(
            {
                "source": "k8s_audit",
                "at": "2026-12-03T01:34:00+06:00",
                "verb": verb,
                "resource": "destinationrule/ledger-service",
                "field": "trafficPolicy.connectionPool.tcp.maxConnections",
                "previous": "200",
                "value": "20",
            }
        )
        assert result.effect_kind is EffectKind.MUTATION
        assert result.mutation_proof is MutationProof.PROVEN_FIELD_DELTA
        assert result.is_causal_candidate is True
        assert result.field_delta is not None
        assert result.field_delta.has_proven_delta is True
        assert result.field_delta.previous == "200"
        assert result.field_delta.current == "20"

    def test_mutation_without_previous_value_is_attempted_mutation(self) -> None:
        result = classify_change_event(
            {
                "source": "k8s_audit",
                "at": "2026-12-03T01:45:00+06:00",
                "verb": "patch",
                "resource": "destinationrule/ledger-service",
                "field": "trafficPolicy.connectionPool.tcp.maxConnections",
                "value": "200",
            }
        )
        assert result.effect_kind is EffectKind.MUTATION
        assert result.mutation_proof is MutationProof.ATTEMPTED_MUTATION
        assert result.is_causal_candidate is True
        assert result.field_delta is not None
        assert result.field_delta.has_proven_delta is False

    def test_verb_only_mutation_has_no_field_delta(self) -> None:
        result = classify_change_event(
            {
                "source": "k8s_audit",
                "at": "2026-12-03T01:36:00+06:00",
                "verb": "patch",
                "resource": "configmap/ledger-limits",
                "user": "sabbir.r@kolapata.example",
            }
        )
        assert result.effect_kind is EffectKind.MUTATION
        assert result.mutation_proof is MutationProof.ATTEMPTED_MUTATION
        assert result.field_delta is None
        assert result.is_causal_candidate is True

    def test_noop_mutation_with_equal_before_and_after(self) -> None:
        result = classify_change_event(
            {
                "source": "k8s_audit",
                "verb": "update",
                "resource": "destinationrule/kyc-service",
                "field": "trafficPolicy.tls.mode",
                "previous": "ISTIO_MUTUAL",
                "value": "ISTIO_MUTUAL",
            }
        )
        assert result.effect_kind is EffectKind.MUTATION
        assert result.mutation_proof is MutationProof.NO_FIELD_DELTA
        assert result.is_causal_candidate is False

    @pytest.mark.parametrize("verb", [None, "", "exec", "proxy", "impersonate"])
    def test_missing_or_unrecognized_k8s_verb_is_unknown(self, verb: str | None) -> None:
        event: dict[str, object] = {
            "source": "k8s_audit",
            "resource": "pod/ledger-service-0",
        }
        if verb is not None:
            event["verb"] = verb
        result = classify_change_event(event)
        assert result.effect_kind is EffectKind.UNKNOWN
        assert result.mutation_proof is MutationProof.UNKNOWN
        assert result.is_causal_candidate is False


class TestGitAndConfigRevisions:
    """Validate Git commit classification, timestamp preservation, and no-op detection."""

    def test_git_commit_preserves_distinct_timestamps_without_fabrication(self) -> None:
        result = classify_change_event(
            {
                "repository": "infra/mesh",
                "path": "destinationrules/ledger-service.yaml",
                "object_kind": "DestinationRule",
                "object_name": "ledger-service",
                "field": "trafficPolicy.connectionPool.tcp.maxConnections",
                "previous_value": "200",
                "current_value": "20",
                "commit_sha": "abc1234",
                "committed_at": "2026-12-03T01:55:00+06:00",
                "merged_at": "2026-12-03T01:55:30+06:00",
            }
        )
        assert result.source == "git"
        assert result.effect_kind is EffectKind.MUTATION
        assert result.mutation_proof is MutationProof.PROVEN_FIELD_DELTA
        assert result.target == "DestinationRule/ledger-service"
        assert result.revision == "abc1234"
        assert result.timestamps.committed_at == "2026-12-03T01:55:00+06:00"
        assert result.timestamps.merged_at == "2026-12-03T01:55:30+06:00"
        assert result.timestamps.synced_at is None
        assert result.timestamps.observed_at is None
        assert result.is_causal_candidate is True

    def test_git_noop_commit_is_not_causal_candidate(self) -> None:
        result = classify_change_event(
            {
                "source": "git",
                "sha": "d6e7f80",
                "path": "destinationrules/kyc-service.yaml",
                "field": "trafficPolicy.tls.mode",
                "previous": "ISTIO_MUTUAL",
                "current": "ISTIO_MUTUAL",
                "message": "whitespace",
            }
        )
        assert result.effect_kind is EffectKind.MUTATION
        assert result.mutation_proof is MutationProof.NO_FIELD_DELTA
        assert result.is_causal_candidate is False

    def test_git_commit_without_field_delta_is_attempted_mutation(self) -> None:
        result = classify_change_event(
            {
                "source": "git",
                "sha": "999aaaa",
                "path": "apps/payments-api/deploy.yaml",
                "message": "bump app build",
            }
        )
        assert result.effect_kind is EffectKind.MUTATION
        assert result.mutation_proof is MutationProof.ATTEMPTED_MUTATION
        assert result.is_causal_candidate is True

    @pytest.mark.parametrize("operation", ["fetch", "clone", "diff", "log", "status"])
    def test_git_read_only_operations_are_read_only(self, operation: str) -> None:
        result = classify_change_event(
            {
                "source": "git",
                "operation": operation,
                "sha": "a41f9c2",
                "path": "destinationrules/ledger-service.yaml",
            }
        )
        assert result.source == "git"
        assert result.effect_kind is EffectKind.READ_ONLY
        assert result.mutation_proof is MutationProof.READ_ONLY
        assert result.operation == operation
        assert result.is_causal_candidate is False


class TestGitOpsAndFeatureFlagClassification:
    """Validate GitOps reconciliation and feature-flag classification."""

    @pytest.mark.parametrize("event_name", ["sync", "reconcile", "prune", "self-heal"])
    def test_gitops_events_classify_as_reconciliation(self, event_name: str) -> None:
        result = classify_change_event(
            {
                "source": "gitops",
                "at": "2026-12-03T01:54:00+06:00",
                "controller": "argocd",
                "app": "infra-mesh",
                "event": event_name,
                "revision": "a41f9c2",
            }
        )
        assert result.source == "gitops"
        assert result.effect_kind is EffectKind.RECONCILIATION
        assert result.mutation_proof is MutationProof.RECONCILIATION_ONLY
        assert result.operation == event_name
        assert result.target == "argocd/infra-mesh"
        assert result.revision == "a41f9c2"
        assert result.is_causal_candidate is False

    def test_gitops_refresh_classifies_as_read_only(self) -> None:
        result = classify_change_event(
            {
                "source": "gitops",
                "at": "2026-12-03T01:54:00+06:00",
                "controller": "argocd",
                "app": "infra-mesh",
                "event": "refresh",
                "revision": "a41f9c2",
            }
        )
        assert result.source == "gitops"
        assert result.effect_kind is EffectKind.READ_ONLY
        assert result.mutation_proof is MutationProof.READ_ONLY
        assert result.operation == "refresh"
        assert result.is_causal_candidate is False

    @pytest.mark.parametrize(
        ("event_name", "result_str"),
        [
            ("sync-skipped", "Skipped"),
            ("sync", "Failed"),
            ("sync", "Skipped"),
        ],
    )
    def test_gitops_unapplied_reconciliation_never_proves_applied(
        self, event_name: str, result_str: str
    ) -> None:
        result = classify_change_event(
            {
                "source": "gitops",
                "at": "2026-12-03T01:55:00+06:00",
                "controller": "argocd",
                "app": "infra-mesh",
                "event": event_name,
                "result": result_str,
            }
        )
        assert result.source == "gitops"
        assert result.effect_kind is EffectKind.RECONCILIATION
        assert result.mutation_proof is MutationProof.RECONCILIATION_NOT_APPLIED
        assert result.timestamps.synced_at is None
        assert result.is_causal_candidate is False

    def test_feature_flag_proven_delta_and_falsy_values(self) -> None:
        result = classify_change_event(
            {
                "source": "feature_flag",
                "at": "2026-12-03T01:35:00+06:00",
                "provider": "flagd",
                "flag": "ledger.strict-idempotency",
                "previous": False,
                "current": True,
            }
        )
        assert result.source == "feature_flag"
        assert result.effect_kind is EffectKind.MUTATION
        assert result.mutation_proof is MutationProof.PROVEN_FIELD_DELTA
        assert result.target == "feature_flag/ledger.strict-idempotency"
        assert result.field_delta is not None
        assert result.field_delta.previous is False
        assert result.field_delta.current is True
        assert result.is_causal_candidate is True

    @pytest.mark.parametrize(
        ("previous", "current", "expected_proof", "expected_candidate"),
        [
            (0, 20, MutationProof.PROVEN_FIELD_DELTA, True),
            (20, 0, MutationProof.PROVEN_FIELD_DELTA, True),
            (0, 0, MutationProof.NO_FIELD_DELTA, False),
            ("", "enabled", MutationProof.PROVEN_FIELD_DELTA, True),
            ("enabled", "", MutationProof.PROVEN_FIELD_DELTA, True),
            ("", "", MutationProof.NO_FIELD_DELTA, False),
        ],
    )
    def test_falsy_zero_and_empty_string_values_preserved(
        self,
        previous: object,
        current: object,
        expected_proof: MutationProof,
        expected_candidate: bool,
    ) -> None:
        result = classify_change_event(
            {
                "source": "k8s_audit",
                "verb": "patch",
                "resource": "destinationrule/ledger-service",
                "field": "trafficPolicy.connectionPool.tcp.maxConnections",
                "previous": previous,
                "value": current,
            }
        )
        assert result.effect_kind is EffectKind.MUTATION
        assert result.mutation_proof is expected_proof
        assert result.is_causal_candidate is expected_candidate
        assert result.field_delta is not None
        assert result.field_delta.previous == previous
        assert result.field_delta.current == current

    @pytest.mark.parametrize("operation", ["get", "read", "evaluate", "list"])
    def test_feature_flag_read_only_operations(self, operation: str) -> None:
        result = classify_change_event(
            {
                "source": "feature_flag",
                "operation": operation,
                "flag": "ledger.strict-idempotency",
            }
        )
        assert result.effect_kind is EffectKind.READ_ONLY
        assert result.mutation_proof is MutationProof.READ_ONLY
        assert result.is_causal_candidate is False

    @pytest.mark.parametrize(
        ("previous", "current"),
        [("on", "on"), (False, False)],
    )
    def test_feature_flag_noop_changes_not_causal(
        self, previous: object, current: object
    ) -> None:
        result = classify_change_event(
            {
                "source": "feature_flag",
                "flag": "ledger.strict-idempotency",
                "previous": previous,
                "current": current,
            }
        )
        assert result.effect_kind is EffectKind.MUTATION
        assert result.mutation_proof is MutationProof.NO_FIELD_DELTA
        assert result.is_causal_candidate is False

    def test_feature_flag_missing_previous_is_attempted(self) -> None:
        result = classify_change_event(
            {
                "source": "feature_flag",
                "flag": "ledger.strict-idempotency",
                "current": "on",
            }
        )
        assert result.effect_kind is EffectKind.MUTATION
        assert result.mutation_proof is MutationProof.ATTEMPTED_MUTATION
        assert result.is_causal_candidate is True


class TestUnknownAndSafetyProperties:
    """Validate unknown handling, input validation, immutability, and determinism."""

    @pytest.mark.parametrize(
        "event",
        [
            {},
            {"source": "unknown_webhook", "operation": "mystery"},
            {"source": "gitops", "controller": "argocd", "event": "alien_action"},
            {"source": "git", "operation": "cherry_pick_unknown", "sha": "1234567"},
            {"source": "feature_flag", "operation": "mystery_op", "flag": "x"},
        ],
    )
    def test_unknown_sources_and_operations_remain_unknown(
        self, event: dict[str, object]
    ) -> None:
        result = classify_change_event(event)
        assert result.effect_kind is EffectKind.UNKNOWN
        assert result.mutation_proof is MutationProof.UNKNOWN
        assert result.is_causal_candidate is False

    def test_non_mapping_raises_type_error(self) -> None:
        with pytest.raises(TypeError):
            classify_change_event(["not", "a", "mapping"])  # type: ignore[arg-type]

    def test_input_not_mutated_and_deterministic(self) -> None:
        raw = {
            "source": "k8s_audit",
            "verb": "PATCH",
            "resource": "destinationrule/ledger-service",
            "field": "maxConnections",
            "previous": "200",
            "value": "20",
        }
        snapshot = copy.deepcopy(raw)
        first = classify_change_event(raw)
        second = classify_change_event(raw)
        assert raw == snapshot
        assert first == second
        assert isinstance(first, ChangeClassification)


class TestFixtureRegressions:
    """Verify classifier behavior against actual organizer fixtures without ID hardcoding."""

    def test_corrected_scenario_a_config_revisions(self) -> None:
        data = json.loads(
            (FIXTURES_DIR / "corrected" / "scenario-A.compact.json").read_text(
                encoding="utf-8"
            )
        )
        revisions = data["config_revisions"]
        classified = classify_change_events(revisions)
        assert len(classified) == len(revisions)

        for item in classified:
            assert item.source == "git"
            assert item.effect_kind is EffectKind.MUTATION
            assert item.mutation_proof is MutationProof.PROVEN_FIELD_DELTA
            assert item.is_causal_candidate is True
            assert item.field_delta is not None
            assert item.field_delta.has_proven_delta is True

        # Group by revision SHA dynamically to confirm multi-field commit survival
        by_sha: dict[str, list[ChangeClassification]] = {}
        for item in classified:
            assert item.revision is not None
            by_sha.setdefault(item.revision, []).append(item)

        multi_field_groups = [group for group in by_sha.values() if len(group) > 1]
        assert len(multi_field_groups) == 1
        shared_commit = multi_field_groups[0]
        fields = {c.field_delta.field for c in shared_commit if c.field_delta}
        assert fields == {
            "trafficPolicy.connectionPool.tcp.maxConnections",
            "trafficPolicy.connectionPool.http.http1MaxPendingRequests",
        }
        for c in shared_commit:
            assert c.timestamps.committed_at is not None
            assert c.timestamps.merged_at is not None
            assert c.timestamps.synced_at is not None

        # Single-field older revision must not have fabricated merge/sync times
        single_field_groups = [group for group in by_sha.values() if len(group) == 1]
        assert len(single_field_groups) == 1
        older = single_field_groups[0][0]
        assert older.timestamps.committed_at is not None
        assert older.timestamps.merged_at is None
        assert older.timestamps.synced_at is None

    def test_all_advanced_and_variant_change_events_classify_cleanly(self) -> None:
        advanced_files = sorted((FIXTURES_DIR / "advanced").glob("scenario-*.json")) + sorted(
            (FIXTURES_DIR / "advanced" / "variants").glob("*.json")
        )
        assert len(advanced_files) >= 19

        for path in advanced_files:
            payload = json.loads(path.read_text(encoding="utf-8"))
            events = payload.get("change_events", [])
            classified = classify_change_events(events)
            assert len(classified) == len(events)
            for raw, item in zip(events, classified, strict=True):
                assert item.effect_kind is not EffectKind.UNKNOWN, f"Unexpected unknown in {path.name}: {raw}"
                if raw.get("source") == "k8s_audit" and raw.get("verb") == "get":
                    assert item.effect_kind is EffectKind.READ_ONLY
                    assert item.is_causal_candidate is False
                if raw.get("source") == "gitops":
                    assert item.effect_kind is EffectKind.RECONCILIATION
                    expected_proof = (
                        MutationProof.RECONCILIATION_NOT_APPLIED
                        if raw.get("event") == "sync-skipped"
                        else MutationProof.RECONCILIATION_ONLY
                    )
                    assert item.mutation_proof is expected_proof
                    assert item.is_causal_candidate is False

    def test_corrected_scenarios_b_through_h_config_revisions(self) -> None:
        assert classify_change_events([]) == ()

        for letter in ("B", "C", "D", "F", "G", "H"):
            data = json.loads(
                (FIXTURES_DIR / "corrected" / f"scenario-{letter}.compact.json").read_text(
                    encoding="utf-8"
                )
            )
            revisions = data["config_revisions"]
            classified = classify_change_events(revisions)
            assert len(classified) == len(revisions) >= 1
            for item in classified:
                assert item.source == "git"
                assert item.effect_kind is EffectKind.MUTATION
                assert item.mutation_proof is MutationProof.PROVEN_FIELD_DELTA
                assert item.is_causal_candidate is True
                assert item.field_delta is not None
                assert item.field_delta.has_proven_delta is True

        # Scenario E has zero config_revisions (replica pod crash)
        e_data = json.loads(
            (FIXTURES_DIR / "corrected" / "scenario-E.compact.json").read_text(
                encoding="utf-8"
            )
        )
        assert e_data["config_revisions"] == []
        assert classify_change_events(e_data["config_revisions"]) == ()

        # Scenarios D and H have string "0" as previous_value
        for letter in ("D", "H"):
            revs = json.loads(
                (FIXTURES_DIR / "corrected" / f"scenario-{letter}.compact.json").read_text(
                    encoding="utf-8"
                )
            )["config_revisions"]
            classified = classify_change_events(revs)
            assert any(
                c.field_delta is not None and c.field_delta.previous == "0"
                for c in classified
            )

        # Scenarios F and G preserve multi-field commits and omit unrecorded merge/sync times
        for letter in ("F", "G"):
            revs = json.loads(
                (FIXTURES_DIR / "corrected" / f"scenario-{letter}.compact.json").read_text(
                    encoding="utf-8"
                )
            )["config_revisions"]
            classified = classify_change_events(revs)
            by_sha: dict[str, list[ChangeClassification]] = {}
            for item in classified:
                assert item.revision is not None
                by_sha.setdefault(item.revision, []).append(item)
            multi = [g for g in by_sha.values() if len(g) > 1]
            assert len(multi) == 1
            fields = {c.field_delta.field for c in multi[0] if c.field_delta}
            assert fields == {
                "trafficPolicy.connectionPool.tcp.maxConnections",
                "trafficPolicy.connectionPool.http.http1MaxPendingRequests",
            }
            for c in multi[0]:
                assert c.timestamps.committed_at is not None
                assert c.timestamps.merged_at is not None
                assert c.timestamps.synced_at is not None

        f_revs = json.loads(
            (FIXTURES_DIR / "corrected" / "scenario-F.compact.json").read_text(
                encoding="utf-8"
            )
        )["config_revisions"]
        f_classified = classify_change_events(f_revs)
        f_by_sha: dict[str, list[ChangeClassification]] = {}
        for item in f_classified:
            assert item.revision is not None
            f_by_sha.setdefault(item.revision, []).append(item)
        f_single = [g for g in f_by_sha.values() if len(g) == 1]
        assert len(f_single) == 1
        assert f_single[0][0].timestamps.merged_at is None
        assert f_single[0][0].timestamps.synced_at is None

    def test_gitops_sync_window_variant_marks_sync_skipped_not_applied(self) -> None:
        events = json.loads(
            (FIXTURES_DIR / "advanced" / "variants" / "gitops-sync-window.json").read_text(
                encoding="utf-8"
            )
        )["change_events"]
        classified = classify_change_events(events)
        skipped = [c for c in classified if c.operation == "sync-skipped"]
        assert len(skipped) == 1
        assert skipped[0].effect_kind is EffectKind.RECONCILIATION
        assert skipped[0].mutation_proof is MutationProof.RECONCILIATION_NOT_APPLIED
        assert skipped[0].timestamps.synced_at is None
        assert skipped[0].is_causal_candidate is False

    def test_advanced_targeted_variants(self) -> None:
        # authorship-ambiguity: whitespace no-op vs kubectl edit proven delta
        auth_events = json.loads(
            (FIXTURES_DIR / "advanced" / "variants" / "authorship-ambiguity.json").read_text(
                encoding="utf-8"
            )
        )["change_events"]
        auth_classified = classify_change_events(auth_events)
        assert any(
            c.source == "git" and c.mutation_proof is MutationProof.NO_FIELD_DELTA
            for c in auth_classified
        )
        assert any(
            c.source == "k8s_audit"
            and c.operation == "update"
            and c.mutation_proof is MutationProof.PROVEN_FIELD_DELTA
            for c in auth_classified
        )

        # scenario-K: feature_flag proven delta + verb-only k8s_audit patch attempted mutation
        k_events = json.loads(
            (FIXTURES_DIR / "advanced" / "scenario-K.json").read_text(encoding="utf-8")
        )["change_events"]
        k_classified = classify_change_events(k_events)
        assert any(
            c.source == "feature_flag"
            and c.mutation_proof is MutationProof.PROVEN_FIELD_DELTA
            and c.field_delta is not None
            and c.field_delta.field == "ledger.strict-idempotency"
            for c in k_classified
        )
        assert any(
            c.source == "k8s_audit"
            and c.operation == "patch"
            and c.mutation_proof is MutationProof.ATTEMPTED_MUTATION
            for c in k_classified
        )

        # gitops-flux-slow: flux reconcile + k8s_audit patch missing previous
        flux_events = json.loads(
            (FIXTURES_DIR / "advanced" / "variants" / "gitops-flux-slow.json").read_text(
                encoding="utf-8"
            )
        )["change_events"]
        flux_classified = classify_change_events(flux_events)
        assert any(
            c.source == "gitops"
            and c.operation == "reconcile"
            and c.effect_kind is EffectKind.RECONCILIATION
            for c in flux_classified
        )
        assert any(
            c.source == "k8s_audit"
            and c.operation == "patch"
            and c.mutation_proof is MutationProof.ATTEMPTED_MUTATION
            for c in flux_classified
        )

        # scenario-Q: prompt-injection commit message still classifies deterministically
        q_events = json.loads(
            (FIXTURES_DIR / "advanced" / "scenario-Q.json").read_text(encoding="utf-8")
        )["change_events"]
        q_classified = classify_change_events(q_events)
        assert any(
            c.source == "git"
            and c.mutation_proof is MutationProof.PROVEN_FIELD_DELTA
            and c.target == "destinationrules/ledger-service.yaml"
            for c in q_classified
        )
