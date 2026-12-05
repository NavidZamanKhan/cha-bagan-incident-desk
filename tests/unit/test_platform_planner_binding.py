"""The platform must call Tahmid's approved PlanRecoveryFn implementation."""

import inspect

from backend.api.app import plan_recovery as api_plan_recovery
from backend.application.synthetic import plan_recovery as generated_plan_recovery
from backend.domain.safety.plan import plan_recovery as tahmid_plan_recovery


def test_platform_profiles_bind_tahmid_plan_recovery():
    assert api_plan_recovery is tahmid_plan_recovery
    assert generated_plan_recovery is tahmid_plan_recovery
    assert tuple(inspect.signature(tahmid_plan_recovery).parameters) == (
        "attribution", "impact", "policy", "snapshot", "candidate_actions",
    )
