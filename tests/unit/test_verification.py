import json
from pathlib import Path
from backend.adapters.telemetry.normalize import normalize_requests
from backend.contracts.common import RunContext, Scope, TimeWindow
from backend.contracts.enums import DataQuality, ReceiptStatus, SliMethod, VerificationDisposition
from backend.contracts.models import EffectReceipt, SliEvaluation, SyncObservation
from backend.domain.signals.evaluation import evaluate_sli
from backend.domain.signals.verification import verify_recovery

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "corrected"
SCOPE = Scope("fixture", service="payments-api")

def receipt(status=ReceiptStatus.APPLIED):
    return EffectReceipt(command_id="cmd-1", status=status, effect_key="k1", target="DestinationRule/ledger-service",
    before={"maxConnections": "20"}, after={"maxConnections": "200"})

def sync(synced=True, applied="abc"):
    return SyncObservation(target="DestinationRule/ledger-service", desired_sha="abc", applied_sha=applied, synced=synced, observed_at="2026-12-02T20:10:00Z")

def sample(minute: int, bad: int, total: int = 6000) -> SliEvaluation:
    start, end = f"2026-12-02T20:{10 + minute:02d}:00Z", f"2026-12-02T20:{11 + minute:02d}:00Z"
    return SliEvaluation(id=f"sli-post-{minute}", scope=SCOPE, objective=0.999, method=SliMethod.OCCURRENCES,
    window=TimeWindow(start, end), good=total - bad, bad=bad, total=total, unit="requests", coverage=1.0, quality=DataQuality.MEASURED, config_version="cfg-1")

def sli_from_fixture(scenario: str) -> SliEvaluation:
    data = json.loads((FIXTURES / f"scenario-{scenario}.compact.json").read_text(encoding="utf-8"))
    block = data["request_observations"]
    rows = tuple(dict(zip(block["columns"], r)) for r in block["rows"])
    window = TimeWindow(data["window"]["start"], data["window"]["end"])
    ctx = RunContext(f"run-{scenario}", SCOPE, data["window"]["end"], "cfg-1", "fixture", "c")
    obs, _ = normalize_requests(rows, window, ctx)
    return evaluate_sli(obs, window, {}, ctx)

def test_recovered_three_good_minutes_passes():
    v = verify_recovery(receipt(), sync(), (sample(0, 2), sample(1, 1), sample(2, 0)), {})
    assert v.disposition is VerificationDisposition.PASS
    assert v.cause_removed is True and v.symptom_resolved is True
    assert v.hold_start == "2026-12-02T20:10:00Z" and v.hold_end == "2026-12-02T20:13:00Z"

def test_h_service_down_after_fix_escalates():
    v = verify_recovery(receipt(), sync(), (sli_from_fixture("H"),), {})
    assert v.disposition is VerificationDisposition.FAIL
    assert v.remaining_gap == "SERVICE_DOWN_AFTER_ACTION"

def test_m_cause_removed_symptom_persists_holds():
    v = verify_recovery(receipt(), sync(), (sample(0, 300), sample(1, 280), sample(2, 290)), {})
    assert v.disposition is VerificationDisposition.HOLD
    assert v.cause_removed is True and v.symptom_resolved is False
    assert v.remaining_gap == "CAUSE_REMOVED_SYMPTOM_PERSISTS"

def test_no_data_never_passes():
    v = verify_recovery(receipt(), sync(), (), {})
    assert v.disposition is VerificationDisposition.UNKNOWN
    assert v.symptom_resolved is None

def test_too_few_good_minutes_is_not_enough():
    v = verify_recovery(receipt(), sync(), (sample(0, 0), sample(1, 0)), {})
    assert v.disposition is VerificationDisposition.UNKNOWN
    assert v.remaining_gap == "HOLD_INCOMPLETE:2/3"

def test_sync_failed_escalates():
    v = verify_recovery(receipt(), sync(synced=False, applied="old"), (sample(0, 0),) * 3, {})
    assert v.disposition is VerificationDisposition.FAIL
    assert v.cause_removed is False and v.remaining_gap == "SYNC_FAILED"

def test_action_failed_escalates():
    v = verify_recovery(receipt(ReceiptStatus.FAILED), None, (), {})
    assert v.disposition is VerificationDisposition.FAIL

def test_symptom_gone_but_cause_unconfirmed_needs_review():
    v = verify_recovery(receipt(), None, (sample(0, 0), sample(1, 0), sample(2, 0)), {})
    assert v.disposition is VerificationDisposition.HOLD
    assert v.remaining_gap == "SYMPTOM_RESOLVED_CAUSE_UNCONFIRMED"

def test_hold_length_comes_from_config():
    v = verify_recovery(receipt(), sync(), (sample(0, 0), sample(1, 0)), {"min_hold_intervals": 2})
    assert v.disposition is VerificationDisposition.PASS