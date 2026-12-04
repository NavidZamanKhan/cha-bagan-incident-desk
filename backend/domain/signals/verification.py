from typing import Any
from backend.contracts.enums import DataQuality, ReceiptStatus, VerificationDisposition
from backend.contracts.models import EffectReceipt, SliEvaluation, SyncObservation, Verification

DEFAULT_VERIFY_POLICY = {
    "min_hold_intervals": 3, 
    "min_requests": 10,    
    "escalate_error_rate": 0.5,
}

def load_verify_policy(policy: dict[str, Any] | None) -> dict[str, Any]:
    merged = dict(DEFAULT_VERIFY_POLICY)
    if policy:
        block = policy.get("verification")
        if isinstance(block, dict):
            merged.update(block)
        merged.update({k: v for k, v in policy.items() if k in DEFAULT_VERIFY_POLICY})
    return merged

def check_cause(receipt: EffectReceipt, sync: SyncObservation | None) -> tuple[bool | None, str | None]:
    if receipt.status in (ReceiptStatus.FAILED, ReceiptStatus.REFUSED):
        return False, f"ACTION_{receipt.status.value.upper()}"
    if receipt.status is not ReceiptStatus.APPLIED:
        return None, f"ACTION_{receipt.status.value.upper()}"
    if sync is None or sync.synced is None:
        return None, "SYNC_UNKNOWN"
    if sync.synced is False or (sync.applied_sha and sync.applied_sha != sync.desired_sha):
        return False, "SYNC_FAILED"
    return True, None


def error_rate(sample: SliEvaluation) -> float | None:
    if sample.bad is None or not sample.total:
        return None
    return sample.bad / sample.total

def usable(sample: SliEvaluation, min_requests: int) -> bool:
    return (sample.quality is DataQuality.MEASURED and sample.total is not None
            and sample.total >= min_requests and error_rate(sample) is not None)

def check_symptom(samples: tuple[SliEvaluation, ...], rules: dict[str, Any]) -> tuple[bool | None, str | None, bool]:
    good = [s for s in samples if usable(s, rules["min_requests"])]
    if not good:
        return None, "NO_POST_EFFECT_DATA", False

    latest = error_rate(good[-1])
    if latest >= rules["escalate_error_rate"]:
        return False, "SERVICE_DOWN_AFTER_ACTION", True

    need = int(rules["min_hold_intervals"])
    window = good[-need:]
    on_target = [error_rate(s) <= (1 - s.objective) for s in window]
    if not on_target[-1]:
        return False, "SYMPTOM_PERSISTS", False
    if len(window) < need:
        return None, f"HOLD_INCOMPLETE:{len(window)}/{need}", False
    if not all(on_target):
        return None, "HOLD_BROKEN:not every interval met target", False
    return True, None, False

def verify_recovery(receipt: EffectReceipt, sync_observation: SyncObservation | None,
    post_effect_sli: tuple[SliEvaluation, ...], policy: dict[str, Any]) -> Verification:
    rules = load_verify_policy(policy)
    cause, cause_gap = check_cause(receipt, sync_observation)
    symptom, symptom_gap, down = check_symptom(post_effect_sli, rules)

    if cause is False or down:
        disposition = VerificationDisposition.FAIL    
        gap = cause_gap if cause is False else symptom_gap
    elif cause is True and symptom is True:
        disposition, gap = VerificationDisposition.PASS, None
    elif cause is True and symptom is False:
        disposition, gap = VerificationDisposition.HOLD, "CAUSE_REMOVED_SYMPTOM_PERSISTS"   # M
    elif cause is None and symptom is True:
        disposition, gap = VerificationDisposition.HOLD, "SYMPTOM_RESOLVED_CAUSE_UNCONFIRMED"
    else:
        disposition, gap = VerificationDisposition.UNKNOWN, cause_gap or symptom_gap

    used = [s for s in post_effect_sli if usable(s, rules["min_requests"])][-int(rules["min_hold_intervals"]):]
    return Verification(
        id=f"ver-{receipt.command_id}",
        action_ref=receipt.command_id,
        cause_removed=cause,
        symptom_resolved=symptom,
        hold_start=used[0].window.start if used else None,
        hold_end=used[-1].window.end if used else None,
        coverage=min(1.0, len(used) / int(rules["min_hold_intervals"])) if post_effect_sli else None,
        sli_refs=tuple(s.id for s in post_effect_sli),
        disposition=disposition,
        sync_ref=sync_observation.desired_sha if sync_observation else None,
        remaining_gap=gap,
    )