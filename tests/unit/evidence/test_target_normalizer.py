"""Unit and fixture-backed tests for deterministic target & timestamp normalization."""

from __future__ import annotations

import ast
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from backend.contracts.common import TimeWindow
from backend.intelligence.evidence.target_normalizer import (
    NormalizedTarget,
    NormalizedTimestamp,
    TargetNormalizationRule,
    TimestampStatus,
    build_change_window,
    normalize_target,
    normalize_timestamp,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES_DIR = REPO_ROOT / "fixtures"


class TestArchitecturalPurity:
    """Verify stdlib + backend.contracts purity and zero I/O in target_normalizer."""

    def test_imports_only_stdlib_and_contracts_and_performs_no_io(self) -> None:
        source_path = (
            REPO_ROOT / "backend" / "intelligence" / "evidence" / "target_normalizer.py"
        )
        tree = ast.parse(source_path.read_text(encoding="utf-8"))

        forbidden_io = {
            "os",
            "pathlib",
            "io",
            "urllib",
            "http",
            "socket",
            "json",
            "subprocess",
            "shutil",
        }
        imported_roots: set[str] = set()
        imported_modules: set[str] = set()
        open_calls: list[str] = []

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
                    imported_modules.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])
                imported_modules.add(node.module)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id == "open":
                    open_calls.append("open")

        non_stdlib = imported_roots - sys.stdlib_module_names
        assert non_stdlib == {"backend"}, f"Unexpected external imports: {non_stdlib}"
        for mod in imported_modules:
            if mod.startswith("backend"):
                assert mod.startswith("backend.contracts"), (
                    f"Only backend.contracts imports allowed, found: {mod}"
                )
        assert imported_roots.isdisjoint(forbidden_io)
        assert open_calls == []


class TestTargetNormalization:
    """Validate conservative, fixture-backed target normalization."""

    @pytest.mark.parametrize(
        ("raw", "expected", "expected_rule"),
        [
            (
                "destinationrules/ledger-service.yaml",
                "DestinationRule/ledger-service",
                TargetNormalizationRule.DESTINATIONRULE_PATH_TO_RESOURCE,
            ),
            (
                "destinationrule/ledger-service",
                "DestinationRule/ledger-service",
                TargetNormalizationRule.DESTINATIONRULE_LOWERCASE_KIND_TO_RESOURCE,
            ),
            (
                "virtualservices/payments-to-ledger.yaml",
                "VirtualService/payments-to-ledger",
                TargetNormalizationRule.VIRTUALSERVICE_PATH_TO_RESOURCE,
            ),
            (
                "envoyfilters/gateway-local-ratelimit.yaml",
                "EnvoyFilter/gateway-local-ratelimit",
                TargetNormalizationRule.ENVOYFILTER_PATH_TO_RESOURCE,
            ),
        ],
    )
    def test_fixture_verified_rules(
        self,
        raw: str,
        expected: str,
        expected_rule: TargetNormalizationRule,
    ) -> None:
        result = normalize_target(raw)
        assert isinstance(result, NormalizedTarget)
        assert result.original == raw
        assert result.normalized == expected
        assert result.rule is expected_rule
        assert result.is_missing is False
        assert result.was_transformed is True

    def test_equivalent_destination_rule_forms_normalize_consistently(self) -> None:
        forms = (
            "DestinationRule/ledger-service",
            "destinationrules/ledger-service.yaml",
            "destinationrule/ledger-service",
        )
        normalized_values = {normalize_target(f).normalized for f in forms}
        assert normalized_values == {"DestinationRule/ledger-service"}

    def test_different_resource_kinds_and_services_remain_distinct(self) -> None:
        assert normalize_target("DestinationRule/ledger-service").normalized != "ledger-service"
        assert (
            normalize_target("configmap/ledger-limits").normalized
            != normalize_target("DestinationRule/ledger-limits").normalized
        )
        assert (
            normalize_target("virtualservices/payments-to-ledger.yaml").normalized
            != normalize_target("envoyfilters/payments-to-ledger.yaml").normalized
        )

    @pytest.mark.parametrize(
        "raw",
        [
            "ledger-service",
            "outbound|8080||ledger-service.payments.svc.cluster.local",
            "ledger-service-canary",
            "ledger-service-waypoint",
            "DestinationRule/ledger-service-canary",
            "configmap/ledger-limits",
            "infra/mesh/kustomization.yaml",
            "deployments/notification-service.yaml",
            "argocd/infra-mesh",
            "Kustomization/infra-mesh",
            "ledger.strict-idempotency",
            "(history rewritten)",
            "outbound|8080|canary|ledger-service.payments.svc.cluster.local",
            "inbound|8080||ledger-service.payments.svc.cluster.local",
            "outbound|8080||ledger-service.example.com",
            "outbound|notaport||ledger-service.payments.svc.cluster.local",
            "LEDGER-SERVICE",
        ],
    )
    def test_unknown_or_unverified_targets_remain_unchanged(self, raw: str) -> None:
        result = normalize_target(raw)
        assert result.original == raw
        assert result.normalized == raw
        assert result.rule is None
        assert result.is_missing is False
        assert result.was_transformed is False

    @pytest.mark.parametrize("raw", [None, "", "   ", "\t\n"])
    def test_missing_and_empty_targets(self, raw: str | None) -> None:
        result = normalize_target(raw)
        assert result.original == raw
        assert result.normalized is None
        assert result.rule is None
        assert result.is_missing is True
        assert result.was_transformed is False

    def test_non_string_target_raises_type_error(self) -> None:
        with pytest.raises(TypeError):
            normalize_target(123)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "raw",
        [
            "outbound|8080||ledger-service.payments.svc.cluster.local",
            "destinationrules/ledger-service.yaml",
            "destinationrule/ledger-service",
            "virtualservices/payments-to-ledger.yaml",
            "envoyfilters/gateway-local-ratelimit.yaml",
            "DestinationRule/ledger-service",
            "configmap/ledger-limits",
            "deployments/notification-service.yaml",
            None,
            "",
        ],
    )
    def test_target_normalization_is_idempotent_and_deterministic(
        self, raw: str | None
    ) -> None:
        first = normalize_target(raw)
        second = normalize_target(raw)
        assert first == second
        assert normalize_target(first.normalized).normalized == first.normalized

    def test_fixture_targets_normalize_without_dropping_unknowns(self) -> None:
        corrected_files = sorted((FIXTURES_DIR / "corrected").glob("scenario-*.json"))
        advanced_files = sorted((FIXTURES_DIR / "advanced").glob("scenario-*.json")) + sorted(
            (FIXTURES_DIR / "advanced" / "variants").glob("*.json")
        )
        assert corrected_files and advanced_files

        observed_targets: set[str] = set()
        for path in corrected_files:
            data = json.loads(path.read_text(encoding="utf-8"))
            for m in data.get("metric_series", []):
                if "cluster" in m.get("labels", {}):
                    observed_targets.add(m["labels"]["cluster"])
            for l in data.get("log_lines", []):
                if l.get("upstream_cluster"):
                    observed_targets.add(l["upstream_cluster"])
            for r in data.get("config_revisions", []):
                if r.get("path"):
                    observed_targets.add(r["path"])
                if r.get("object_kind") and r.get("object_name"):
                    observed_targets.add(f"{r['object_kind']}/{r['object_name']}")

        for path in advanced_files:
            data = json.loads(path.read_text(encoding="utf-8"))
            for ev in data.get("change_events", []):
                for key in ("path", "resource", "flag"):
                    if ev.get(key):
                        observed_targets.add(ev[key])

        assert observed_targets
        for raw in observed_targets:
            res = normalize_target(raw)
            assert res.original == raw
            assert res.normalized is not None
            assert normalize_target(res.normalized).normalized == res.normalized


class TestTimestampNormalization:
    """Validate strict RFC 3339 UTC timestamp normalization."""

    def test_valid_utc_and_offset_equivalence(self) -> None:
        bdt = normalize_timestamp("2026-12-04T08:00:00+06:00")
        utc = normalize_timestamp("2026-12-04T02:00:00Z")

        assert isinstance(bdt, NormalizedTimestamp)
        assert bdt.is_valid is True
        assert bdt.status is TimestampStatus.VALID
        assert bdt.original == "2026-12-04T08:00:00+06:00"
        assert bdt.normalized_utc == "2026-12-04T02:00:00Z"
        assert bdt.utc_datetime == datetime(2026, 12, 4, 2, 0, 0, tzinfo=timezone.utc)

        assert utc.is_valid is True
        assert utc.normalized_utc == bdt.normalized_utc
        assert utc.utc_datetime == bdt.utc_datetime

    @pytest.mark.parametrize(
        ("raw", "expected_utc"),
        [
            ("2026-12-03T02:00:00+06:00", "2026-12-02T20:00:00Z"),
            ("2026-12-03T02:00:00+00:00", "2026-12-03T02:00:00Z"),
            ("2026-12-03T02:00:00-05:30", "2026-12-03T07:30:00Z"),
            ("2026-12-03T02:00:00.125000+06:00", "2026-12-02T20:00:00.125000Z"),
            ("2026-12-03T02:00:00.123456+06:00", "2026-12-02T20:00:00.123456Z"),
            ("2026-12-03T02:00:00.5Z", "2026-12-03T02:00:00.500000Z"),
        ],
    )
    def test_supported_timezone_aware_formats(
        self, raw: str, expected_utc: str
    ) -> None:
        res = normalize_timestamp(raw)
        assert res.is_valid is True
        assert res.normalized_utc == expected_utc
        assert res.original == raw

    @pytest.mark.parametrize(
        "raw",
        [
            "2026-12-04T02:00:00-00:00",
            "2026-12-04T02:00:00.123456-00:00",
        ],
    )
    def test_unknown_offset_minus_zero_is_not_treated_as_confirmed_utc(
        self, raw: str
    ) -> None:
        res = normalize_timestamp(raw)
        assert res.is_valid is False
        assert res.status is TimestampStatus.UNKNOWN_OFFSET
        assert res.original == raw
        assert res.normalized_utc is None
        assert res.utc_datetime is None
        assert res.reason is not None

    def test_naive_timestamp_is_explicitly_rejected_without_inventing_tz(self) -> None:
        res = normalize_timestamp("2026-12-04T08:00:00")
        assert res.is_valid is False
        assert res.status is TimestampStatus.NAIVE
        assert res.original == "2026-12-04T08:00:00"
        assert res.normalized_utc is None
        assert res.utc_datetime is None
        assert res.reason is not None

    @pytest.mark.parametrize(
        "raw",
        [
            "not-a-timestamp",
            "2026-13-01T00:00:00Z",
            "2026-13-01T00:00:00-00:00",
            "2026-12-04",
            "2026-12-04 02:00:00Z",
            "2026-12-04t02:00:00z",
            "2026-12-04T02:00:00+25:00",
            "2026-12-03T02:00:00.1234567Z",
            "2026-12-03T02:00:00.123456789+06:00",
        ],
    )
    def test_invalid_timestamps_preserved_and_flagged(self, raw: str) -> None:
        res = normalize_timestamp(raw)
        assert res.is_valid is False
        assert res.status is TimestampStatus.INVALID
        assert res.original == raw
        assert res.normalized_utc is None
        assert res.utc_datetime is None

    @pytest.mark.parametrize("raw", [None, "", "   "])
    def test_missing_timestamps(self, raw: str | None) -> None:
        res = normalize_timestamp(raw)
        assert res.is_valid is False
        assert res.status is TimestampStatus.MISSING
        assert res.original == raw
        assert res.normalized_utc is None
        assert res.utc_datetime is None

    def test_non_string_timestamp_raises_type_error(self) -> None:
        with pytest.raises(TypeError):
            normalize_timestamp(1700000000)  # type: ignore[arg-type]

    def test_timestamp_normalization_is_idempotent_and_deterministic(self) -> None:
        raw = "2026-12-03T01:55:30+06:00"
        first = normalize_timestamp(raw)
        second = normalize_timestamp(raw)
        assert first == second
        re_normalized = normalize_timestamp(first.normalized_utc)
        assert re_normalized.normalized_utc == first.normalized_utc
        assert re_normalized.utc_datetime == first.utc_datetime


class TestBuildChangeWindow:
    """Validate explicit UTC lookback change-window calculation."""

    def test_normal_lookback_and_original_window_preserved(self) -> None:
        anomaly_window = TimeWindow(
            start="2026-12-03T02:00:00+06:00",
            end="2026-12-03T02:05:00+06:00",
            step_s=60,
        )
        change_window = build_change_window(anomaly_window, lookback_s=3600)

        # Half-open [start, end) normalized to UTC
        assert change_window.start == "2026-12-02T19:05:00Z"
        assert change_window.end == "2026-12-02T20:05:00Z"
        assert change_window.step_s is None

        # Upper boundary matches exact same instant as original end
        assert (
            normalize_timestamp(change_window.end).utc_datetime
            == normalize_timestamp(anomaly_window.end).utc_datetime
        )
        # Original anomaly_window untouched
        assert anomaly_window.start == "2026-12-03T02:00:00+06:00"
        assert anomaly_window.end == "2026-12-03T02:05:00+06:00"
        assert anomaly_window.step_s == 60

    def test_zero_lookback_returns_empty_half_open_interval(self) -> None:
        anomaly_window = TimeWindow(
            start="2026-12-02T20:00:00Z",
            end="2026-12-02T20:05:00Z",
        )
        change_window = build_change_window(anomaly_window, lookback_s=0)
        assert change_window.start == "2026-12-02T20:05:00Z"
        assert change_window.end == "2026-12-02T20:05:00Z"

    def test_negative_lookback_raises_value_error(self) -> None:
        anomaly_window = TimeWindow(
            start="2026-12-02T20:00:00Z",
            end="2026-12-02T20:05:00Z",
        )
        with pytest.raises(ValueError):
            build_change_window(anomaly_window, lookback_s=-1)

    @pytest.mark.parametrize("bad_lookback", [True, False, 3.5, "60", None])
    def test_boolean_and_non_int_lookback_raise_type_error(
        self, bad_lookback: object
    ) -> None:
        anomaly_window = TimeWindow(
            start="2026-12-02T20:00:00Z",
            end="2026-12-02T20:05:00Z",
        )
        with pytest.raises(TypeError):
            build_change_window(anomaly_window, lookback_s=bad_lookback)  # type: ignore[arg-type]

    def test_non_time_window_raises_type_error(self) -> None:
        with pytest.raises(TypeError):
            build_change_window(("2026-12-02T20:00:00Z", "2026-12-02T20:05:00Z"), 60)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad_end", ["2026-12-03T02:05:00", "2026-12-03T02:05:00-00:00", "invalid-ts", ""]
    )
    def test_naive_or_invalid_end_timestamp_raises_value_error(
        self, bad_end: str
    ) -> None:
        anomaly_window = TimeWindow(
            start="2026-12-02T20:00:00Z",
            end=bad_end,
        )
        with pytest.raises(ValueError):
            build_change_window(anomaly_window, lookback_s=300)
