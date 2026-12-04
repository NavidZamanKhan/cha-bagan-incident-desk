from datetime import timezone
from pathlib import Path
import pytest
from backend.adapters.telemetry.fixture_loader import load_scenario

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "corrected"

@pytest.mark.parametrize("scenario", list("ABCDEFGH"))
def test_every_corrected_scenario_loads(scenario: str) -> None:
    data = load_scenario(FIXTURES / f"scenario-{scenario}.compact.json")
    assert data.reading.startswith("corrected")
    assert len(data.requests) > 0

def test_scenario_a_shape() -> None:
    data = load_scenario(FIXTURES / "scenario-A.compact.json")

    assert len(data.requests) == 30_000
    assert data.requests[0].id == "REQ-00001"
    assert data.window.seconds == 300 

    first = data.requests[0]
    assert first.timestamp.tzinfo == timezone.utc
    assert all(data.window.start <= r.timestamp < data.window.end for r in data.requests)

    assert sum(r.is_error for r in data.requests) == 4_260

def test_scenario_b_has_canary_traffic() -> None:
    data = load_scenario(FIXTURES / "scenario-B.compact.json")
    assert sum(r.is_canary for r in data.requests) > 0
