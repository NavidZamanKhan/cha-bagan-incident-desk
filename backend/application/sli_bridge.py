"""Thin optional bridge adapting merged `backend.domain.signals.sli` to canonical pipeline seams.

Fails closed (returns None) when `backend.domain.signals.sli` is not present on the branch.
Never fabricates impact, correlation, attribution, safety guards, or recovery verification.
"""

from __future__ import annotations

import importlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from backend.contracts import (
    DataQuality,
    ExclusionSummary,
    RequestObservation,
    RunContext,
    SliEvaluation,
    SliMethod,
    TimeWindow,
)


def _parse_utc(ts: str) -> datetime:
    parsed = datetime.fromisoformat(ts)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def build_signals_sli_callables() -> tuple[Any, Any] | None:
    """Return `(normalize_requests, evaluate_sli)` backed by Tahmid's merged SLI engine if present."""
    try:
        norm_mod = importlib.import_module("backend.adapters.telemetry.normalize")
        eval_mod = importlib.import_module("backend.domain.signals.evaluation")
        raw_eval = eval_mod.evaluate_sli

        def wrapped_evaluate_sli(
            observations: tuple[RequestObservation, ...],
            window: TimeWindow,
            policy: dict[str, Any],
            context: RunContext,
        ) -> SliEvaluation:
            res = raw_eval(observations, window, policy, context)
            if res.quality is DataQuality.UNAVAILABLE and res.total is None:
                return replace(res, good=0, bad=0, total=0)
            return res

        return norm_mod.normalize_requests, wrapped_evaluate_sli
    except (ImportError, AttributeError):
        pass

    try:
        models_mod = importlib.import_module("backend.domain.signals.models")
        sli_mod = importlib.import_module("backend.domain.signals.sli")
        domain_obs_cls = models_mod.RequestObservation
        rule_cls = sli_mod.ExclusionRule
        domain_eval = sli_mod.evaluate_sli
    except (ImportError, AttributeError):
        return None

    def normalize_requests(
        rows: tuple[dict[str, Any], ...],
        window: TimeWindow,
        context: RunContext,
    ) -> tuple[tuple[RequestObservation, ...], tuple[str, ...]]:
        start = _parse_utc(window.start)
        observations: list[RequestObservation] = []
        for idx, row in enumerate(rows, start=1):
            offset_s = int(row["timestamp"])
            outcome = str(row["outcome"])
            status_code = 503 if outcome == "error" else 200
            observations.append(RequestObservation(
                id=f"REQ-{idx:05d}",
                run_id=context.run_id,
                source_ref=f"fixture:request_observations/{idx}",
                offset_s=offset_s,
                observed_at=(start + timedelta(seconds=offset_s)).isoformat(),
                service=str(row["service"]),
                route=str(row["route"]),
                status_code=status_code,
                latency_ms=float(row.get("latency_ms", 0.0)),
                attempt=int(row.get("attempt_number", 1)),
                is_canary=bool(row.get("is_canary", False)),
                mesh_rejected=bool(row.get("mesh_rejected", False)),
            ))
        return tuple(observations), ()

    def evaluate_sli(
        observations: tuple[RequestObservation, ...],
        window: TimeWindow,
        policy: dict[str, Any],
        context: RunContext,
    ) -> SliEvaluation:
        objective = float(policy.get("objective", 0.999))
        rules = [
            rule_cls(id="canary-route", match={"is_canary": True}),
            rule_cls(id="mesh-local-rate-limit", match={"mesh_rejected": True}),
            rule_cls(id="retried-attempt", match={"attempt_number_gt": 1}),
        ]
        domain_rows = [
            domain_obs_cls(
                id=obs.id,
                timestamp=_parse_utc(obs.observed_at),
                route=obs.route,
                service=obs.service,
                outcome="error" if obs.status_code >= 500 else "success",
                attempt_number=obs.attempt,
                is_canary=obs.is_canary,
                mesh_rejected=obs.mesh_rejected,
                latency_ms=obs.latency_ms,
            )
            for obs in observations
        ]
        res = domain_eval(domain_rows, rules, objective)
        good = res.user_visible.total - res.user_visible.bad
        return SliEvaluation(
            id=f"sli-{context.run_id}",
            scope=context.scope,
            objective=objective,
            method=SliMethod.OCCURRENCES,
            window=window,
            good=good,
            bad=res.user_visible.bad,
            total=res.user_visible.total,
            unit="requests",
            coverage=1.0 if res.user_visible.total else None,
            quality=DataQuality.MEASURED if res.user_visible.total else DataQuality.UNAVAILABLE,
            config_version=context.config_version,
            exclusions=tuple(
                ExclusionSummary(rule=ex.rule_id, removed_total=ex.removed_total,
                                 removed_bad=ex.removed_bad)
                for ex in res.exclusions
            ),
        )

    return normalize_requests, evaluate_sli
