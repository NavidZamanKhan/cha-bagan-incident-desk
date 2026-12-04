"""Validate docs/contracts/openapi.yaml and schema-valid mock payloads in docs/contracts/mocks/."""

import json
import pathlib
from typing import Any
import yaml


ROOT = pathlib.Path(__file__).resolve().parents[2]
OPENAPI_PATH = ROOT / "docs" / "contracts" / "openapi.yaml"
MOCKS_DIR = ROOT / "docs" / "contracts" / "mocks"


def _load_openapi() -> dict[str, Any]:
    return yaml.safe_load(OPENAPI_PATH.read_text(encoding="utf-8"))


def _resolve_ref(spec: dict[str, Any], ref: str) -> dict[str, Any]:
    assert ref.startswith("#/"), f"Unsupported ref {ref!r}"
    cur: Any = spec
    for part in ref[2:].split("/"):
        cur = cur[part]
    return cur


def _assert_matches_schema(spec: dict[str, Any], data: Any, schema: dict[str, Any], path: str = "$") -> None:
    if "$ref" in schema:
        schema = _resolve_ref(spec, schema["$ref"])

    if "oneOf" in schema:
        for option in schema["oneOf"]:
            try:
                _assert_matches_schema(spec, data, option, path)
                return
            except AssertionError:
                continue
        raise AssertionError(f"{path}: value {data!r} matched none of oneOf {schema['oneOf']}")

    expected_type = schema.get("type")
    if isinstance(expected_type, list):
        if data is None and "null" in expected_type:
            return
        non_null = [t for t in expected_type if t != "null"]
        assert len(non_null) == 1
        expected_type = non_null[0]

    if expected_type == "null":
        assert data is None, f"{path}: expected null, got {data!r}"
        return
    if expected_type == "string":
        assert isinstance(data, str), f"{path}: expected string, got {type(data).__name__}"
        if "enum" in schema:
            assert data in schema["enum"], f"{path}: {data!r} not in {schema['enum']}"
        return
    if expected_type == "integer":
        assert isinstance(data, int) and not isinstance(data, bool), f"{path}: expected int, got {data!r}"
        return
    if expected_type == "number":
        assert isinstance(data, (int, float)) and not isinstance(data, bool), f"{path}: expected number, got {data!r}"
        return
    if expected_type == "boolean":
        assert isinstance(data, bool), f"{path}: expected bool, got {data!r}"
        return
    if expected_type == "array":
        assert isinstance(data, list), f"{path}: expected array, got {type(data).__name__}"
        item_schema = schema.get("items")
        if item_schema:
            for idx, item in enumerate(data):
                _assert_matches_schema(spec, item, item_schema, f"{path}[{idx}]")
        return
    if expected_type == "object":
        assert isinstance(data, dict), f"{path}: expected object, got {type(data).__name__}"
        for req in schema.get("required", []):
            assert req in data, f"{path}: missing required field {req!r}"
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extra = set(data.keys()) - set(props.keys())
            assert not extra, f"{path}: unexpected properties {extra}"
        for key, prop_schema in props.items():
            if key in data:
                _assert_matches_schema(spec, data[key], prop_schema, f"{path}.{key}")


def test_openapi_routes_and_refs_resolve() -> None:
    spec = _load_openapi()
    assert spec["openapi"] == "3.1.0"

    expected_paths = {
        "/livez",
        "/readyz",
        "/metrics",
        "/api/v1/session",
        "/api/v1/services",
        "/api/v1/slo",
        "/api/v1/scenarios",
        "/api/v1/runs",
        "/api/v1/runs/{run_id}",
        "/api/v1/observations",
        "/api/v1/evidence/{ref}",
        "/api/v1/revisions",
        "/api/v1/incidents",
        "/api/v1/incidents/{id}",
        "/api/v1/incidents/{id}/attribution",
        "/api/v1/incidents/{id}/plans",
        "/api/v1/incidents/{id}/approvals",
        "/api/v1/incidents/{id}/actions",
        "/api/v1/commands/{command_id}",
        "/api/v1/incidents/{id}/verification",
        "/api/v1/incidents/{id}/closure",
        "/api/v1/history/{entity_id}",
        "/api/v1/incidents/{id}/trajectory",
        "/api/v1/incidents/{id}/control",
        "/api/v1/controls/kill-switch",
        "/api/v1/incidents/{id}/corrections",
        "/api/v1/incidents/{id}/review",
        "/api/v1/evaluation",
        "/api/v1/platform",
    }
    assert expected_paths.issubset(set(spec["paths"].keys()))

    def walk_refs(node: Any) -> None:
        if isinstance(node, dict):
            if "$ref" in node:
                _resolve_ref(spec, node["$ref"])
            for v in node.values():
                walk_refs(v)
        elif isinstance(node, list):
            for item in node:
                walk_refs(item)

    walk_refs(spec)


def test_mock_scenarios_a_b_f_and_refusal_match_openapi_and_section_6() -> None:
    spec = _load_openapi()

    mock_a = json.loads((MOCKS_DIR / "scenario_a_incident.json").read_text(encoding="utf-8"))
    _assert_matches_schema(spec, mock_a, {"$ref": "#/components/schemas/IncidentView"}, "mock_a")
    _assert_matches_schema(spec, mock_a["sli_summary"], {"$ref": "#/components/schemas/SliEvaluation"}, "mock_a.sli")
    assert mock_a["sli_summary"]["bad"] == 4260
    assert mock_a["sli_summary"]["total"] == 30000
    assert mock_a["sli_summary"]["tiers"][0]["burn_short"] == 142.0
    assert mock_a["sli_summary"]["tiers"][0]["burn_long"] is None
    assert mock_a["sli_summary"]["tiers"][0]["page_decision"] is None
    assert len(mock_a["attribution"]["findings"]) == 2
    assert mock_a["verification"] is None

    mock_b = json.loads((MOCKS_DIR / "scenario_b_suppressed.json").read_text(encoding="utf-8"))
    _assert_matches_schema(spec, mock_b, {"$ref": "#/components/schemas/SuppressedObservation"}, "mock_b")
    assert mock_b["incident_id"] is None
    assert mock_b["decision"] == "NO_FAST_PAGE"
    assert mock_b["sli"]["bad"] == 18
    assert mock_b["sli"]["total"] == 25758
    assert mock_b["sli"]["exclusions"][0]["removed_total"] == 4242
    assert mock_b["sli"]["tiers"][0]["page_decision"] is False

    mock_f = json.loads((MOCKS_DIR / "scenario_f_incident.json").read_text(encoding="utf-8"))
    _assert_matches_schema(spec, mock_f, {"$ref": "#/components/schemas/IncidentView"}, "mock_f")
    assert mock_f["lifecycle"] == "AWAITING_APPROVAL"
    guard_codes = [g["reason_code"] for g in mock_f["plans"][0]["actions"][0]["guards"]["guards"]]
    assert guard_codes == ["RECENT_HUMAN_CHANGE", "EMERGENCY_HOLD"]

    mock_f_409 = json.loads((MOCKS_DIR / "scenario_f_refusal_409.json").read_text(encoding="utf-8"))
    assert mock_f_409["http_status"] == 409
    _assert_matches_schema(spec, mock_f_409["error_body"], {"$ref": "#/components/schemas/ErrorBody"}, "mock_f_409.err")
    _assert_matches_schema(spec, mock_f_409["event"], {"$ref": "#/components/schemas/EventEnvelope"}, "mock_f_409.ev")
    assert mock_f_409["error_body"]["error"] == "RECENT_HUMAN_CHANGE"

    cross_branch = json.loads((MOCKS_DIR / "cross_branch_exchange.json").read_text(encoding="utf-8"))
    assert cross_branch["run_id"] == "run-demo"
    assert cross_branch["sli"]["burn_1h"] is None
    assert cross_branch["verification"]["disposition"] == "hold"
