"""Step 14 R13 platform alerts, bounded notification dispatch, and platform meta-SLO.

Reuses Tahmid's `backend.domain.signals` SLO policy and burn-rate helpers when
available, attaches Prometheus/OTel metrics onto the active `TelemetryRuntime`
without modifying teammate-owned telemetry modules, and keeps real remediation
completely disabled.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from typing import Any
from weakref import WeakKeyDictionary

from backend.adapters.persistence.notifications import (
    MemoryAlertNotificationStore,
    PostgresAlertNotificationStore,
)
from backend.adapters.telemetry.runtime import observed, telemetry
from backend.contracts import (
    DomainNotice,
    GuardOutcome,
    GuardTrace,
    Notification,
    ReceiptStatus,
    Severity,
    SliEvaluation,
    SyncObservation,
    Verification,
    VerificationDisposition,
)

ALERT_INDICATOR_PAGE_BURN = "INDICATOR_PAGE_BURN"
ALERT_WORKER_STALLED = "WORKER_STALLED_OR_QUEUE_AGING"
ALERT_SELF_HEAL_CONFLICT = "SELF_HEAL_REVERT_CONFLICT"
ALERT_PLATFORM_DEADMAN = "PLATFORM_DEADMAN"

ALL_ALERT_CODES: tuple[str, ...] = (
    ALERT_INDICATOR_PAGE_BURN,
    ALERT_WORKER_STALLED,
    ALERT_SELF_HEAL_CONFLICT,
    ALERT_PLATFORM_DEADMAN,
)


@dataclass(frozen=True)
class AlertPolicy:
    """Configurable thresholds and retry bounds for R13 platform alerts."""

    page_burn_threshold: float = 14.4
    worker_stale_seconds: int = 30
    max_queue_age_seconds: int = 60
    deadman_stale_seconds: int = 45
    self_heal_window_seconds: int = 30
    max_delivery_attempts: int = 3
    base_backoff_seconds: float = 1.0
    max_backoff_seconds: float = 30.0
    platform_slo_objective: float = 0.999


class _PromAlertInstruments:
    """Prometheus instruments bound once per CollectorRegistry."""

    def __init__(self, registry: Any) -> None:
        from prometheus_client import Counter, Gauge

        self.alerts_active = Gauge(
            "cha_bagan_alerts_active",
            "Currently firing platform alerts by rule code",
            ("code",),
            registry=registry,
        )
        self.alert_transitions = Counter(
            "cha_bagan_alert_transitions_total",
            "Platform alert firing and clearing transitions",
            ("code", "transition"),
            registry=registry,
        )
        self.notifications = Counter(
            "cha_bagan_notifications_total",
            "Notification delivery outcomes",
            ("outcome",),
            registry=registry,
        )
        self.workers_stale = Gauge(
            "cha_bagan_workers_stale",
            "Count of workers with stale heartbeats",
            registry=registry,
        )
        self.outbox_oldest_age = Gauge(
            "cha_bagan_outbox_oldest_age_seconds",
            "Age in seconds of oldest pending or leased outbox item",
            registry=registry,
        )
        self.deadman_healthy = Gauge(
            "cha_bagan_deadman_healthy",
            "1 when independent dead-man monitor is fresh and healthy, 0 otherwise",
            registry=registry,
        )
        self.platform_burn = Gauge(
            "cha_bagan_platform_slo_burn_rate",
            "Platform meta-SLO observed error budget burn rate",
            registry=registry,
        )
        self.platform_budget_remaining = Gauge(
            "cha_bagan_platform_slo_budget_remaining_ratio",
            "Platform meta-SLO remaining error budget ratio",
            registry=registry,
        )
        for code in ALL_ALERT_CODES:
            self.alerts_active.labels(code).set(0)


_REGISTRY_INSTRUMENTS: WeakKeyDictionary[Any, _PromAlertInstruments] = WeakKeyDictionary()


def _instruments_for_current_runtime() -> _PromAlertInstruments | None:
    reg = telemetry().prom_registry
    if reg is None:
        return None
    inst = _REGISTRY_INSTRUMENTS.get(reg)
    if inst is None:
        try:
            inst = _PromAlertInstruments(reg)
            _REGISTRY_INSTRUMENTS[reg] = inst
        except ValueError:
            return None
    return inst


def _load_domain_slo_helpers() -> tuple[Any, Any]:
    """Load Tahmid's `(load_slo_policy, burn)` from `backend.domain.signals` when available."""
    try:
        pol_mod = importlib.import_module("backend.domain.signals.slo_policy")
        eval_mod = importlib.import_module("backend.domain.signals.evaluation")
        return pol_mod.load_slo_policy, eval_mod.burn
    except (ImportError, AttributeError):
        return None, None


def compute_burn_factor(bad: int | None, total: int | None, objective: float) -> float | None:
    """Compute burn rate reusing Tahmid's `burn()` helper when available."""
    _, domain_burn = _load_domain_slo_helpers()
    if domain_burn is not None:
        return domain_burn(bad, total, objective)
    if bad is None or not total or objective >= 1.0:
        return None
    return (bad / total) / (1.0 - objective)


def resolve_page_threshold_and_window(policy_override: dict[str, Any] | None = None) -> tuple[float, int]:
    """Resolve Tier-1 page burn factor and short window seconds from Tahmid's SLO policy."""
    load_policy, _ = _load_domain_slo_helpers()
    if load_policy is not None:
        loaded = load_policy(policy_override, "payments-api")
        ladder = loaded.get("ladder") or ()
        if ladder:
            tier1 = ladder[0]
            try:
                pol_mod = importlib.import_module("backend.domain.signals.slo_policy")
                short_s = int(pol_mod.to_seconds(tier1.get("short", "5m")))
            except (ImportError, AttributeError, ValueError):
                short_s = 300
            return float(tier1.get("factor", 14.4)), short_s
    return 14.4, 300


class PlatformAlertService:
    """Coordinates R13 alert evaluation, duplicate suppression, bounded retries, and metrics."""

    def __init__(
        self,
        store: PostgresAlertNotificationStore | MemoryAlertNotificationStore,
        notification_port: Notification,
        *,
        policy: AlertPolicy | None = None,
    ) -> None:
        self.store = store
        self.notification_port = notification_port
        default_burn, _ = resolve_page_threshold_and_window()
        self.policy = policy or AlertPolicy(page_burn_threshold=default_burn)
        _instruments_for_current_runtime()

    def _backoff_seconds(self, prior_attempts: int) -> float:
        return min(
            self.policy.max_backoff_seconds,
            self.policy.base_backoff_seconds * (2 ** max(0, prior_attempts)),
        )

    def _record_transition_metric(self, code: str, transition: str) -> None:
        inst = _instruments_for_current_runtime()
        if inst is not None:
            inst.alert_transitions.labels(code, transition).inc()
        self._sync_active_gauges()

    def _sync_active_gauges(self) -> None:
        inst = _instruments_for_current_runtime()
        if inst is None:
            return
        try:
            active = self.store.list_alerts(status="active", limit=500)
        except Exception:  # noqa: BLE001 - metrics sync must never fail business paths
            return
        counts = dict.fromkeys(ALL_ALERT_CODES, 0)
        for item in active:
            code = str(item["code"])
            counts[code] = counts.get(code, 0) + 1
        for code, count in counts.items():
            inst.alerts_active.labels(code).set(count)

    @observed("notification")
    def dispatch_pending_notifications(self, limit: int = 25) -> list[dict[str, Any]]:
        """Deliver pending/retryable notifications with `lookup()` dedupe and bounded retries."""
        due = self.store.list_due_deliveries(limit=limit)
        processed: list[dict[str, Any]] = []
        inst = _instruments_for_current_runtime()

        for item in due:
            delivery_key = str(item["delivery_key"])
            prior = self.notification_port.lookup(delivery_key)
            if prior is not None and prior.status is ReceiptStatus.APPLIED:
                updated = self.store.mark_already_delivered(
                    delivery_key,
                    delivered_at=prior.delivered_at,
                    detail=prior.detail or "deduplicated-via-lookup",
                )
                if inst is not None:
                    inst.notifications.labels("deduplicated").inc()
                if updated is not None:
                    processed.append(updated)
                continue

            notice = DomainNotice(
                notice_id=str(item["notice_id"]),
                incident_id=item["incident_id"],
                run_id=item["run_id"],
                severity=Severity(item["severity"]),
                title=str(item["title"]),
                body=str(item["body"]),
                evidence_refs=tuple(item["evidence_refs"]),
            )
            backoff_s = self._backoff_seconds(int(item["attempts"]))
            try:
                receipt = self.notification_port.deliver(notice, delivery_key)
            except Exception as exc:  # noqa: BLE001 - adapter failures trigger bounded retry
                updated = self.store.record_delivery_attempt(
                    delivery_key,
                    succeeded=False,
                    error=f"EXCEPTION:{type(exc).__name__}:{exc}",
                    backoff_seconds=backoff_s,
                )
                if inst is not None and updated is not None:
                    inst.notifications.labels(updated["status"]).inc()
                if updated is not None:
                    processed.append(updated)
                continue

            if receipt.status is ReceiptStatus.APPLIED:
                updated = self.store.record_delivery_attempt(
                    delivery_key,
                    succeeded=True,
                    delivered_at=receipt.delivered_at,
                    detail=receipt.detail,
                )
                if inst is not None:
                    inst.notifications.labels("applied").inc()
            else:
                updated = self.store.record_delivery_attempt(
                    delivery_key,
                    succeeded=False,
                    error=receipt.detail or f"RECEIPT_{receipt.status.value.upper()}",
                    backoff_seconds=backoff_s,
                )
                if inst is not None and updated is not None:
                    inst.notifications.labels(updated["status"]).inc()
            if updated is not None:
                processed.append(updated)

        return processed

    def evaluate_sli_alert(
        self,
        sli: SliEvaluation,
        *,
        incident_id: str | None = None,
        run_id: str | None = None,
        evidence_refs: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        """Alert 1 (14B/R13): Service or platform indicator crosses page burn threshold."""
        if sli.total is None or sli.total <= 0 or sli.bad is None:
            return None
        threshold, default_window_s = resolve_page_threshold_and_window()
        effective_threshold = self.policy.page_burn_threshold or threshold

        tier_paged = any(t.page_decision is True for t in sli.tiers)
        tier_burn_short = next((t.burn_short for t in sli.tiers if t.burn_short is not None), None)
        computed_burn = (
            tier_burn_short
            if tier_burn_short is not None
            else compute_burn_factor(sli.bad, sli.total, sli.objective)
        )
        if computed_burn is None:
            return None

        # Multi-window decision takes precedence when long window is populated; for 5m
        # replay windows (Errata #5, burn_long is None), evaluate short-window burn explicitly.
        has_populated_two_window = any(t.page_decision is not None for t in sli.tiers)
        is_burning = tier_paged if has_populated_two_window else (computed_burn >= effective_threshold)
        window_assumption = (
            "multi_window_sustained" if has_populated_two_window else "short_window_replay_5m"
        )
        entity_key = f"incident:{incident_id}" if incident_id else f"service:{sli.scope.service or 'edge'}"
        refs = tuple(dict.fromkeys([sli.id, *evidence_refs]))

        if is_burning:
            res = self.store.fire_or_touch_alert(
                rule_code=ALERT_INDICATOR_PAGE_BURN,
                entity_key=entity_key,
                severity=Severity.SEV_1,
                title=f"SLI burn {computed_burn:.1f}x exceeds {effective_threshold:.1f}x page threshold",
                condition_summary=(
                    f"burn_rate={computed_burn:.2f}x >= threshold={effective_threshold:.2f}x "
                    f"({sli.bad}/{sli.total} bad against objective={sli.objective})"
                ),
                window_seconds=default_window_s,
                recovery_condition=(
                    f"Measured burn_rate < {effective_threshold:.2f}x across recovery hold window"
                ),
                body=(
                    f"User-visible SLI {sli.id} for {sli.scope.service or 'edge'} is burning error budget "
                    f"at {computed_burn:.2f}x (threshold {effective_threshold:.2f}x, {window_assumption})."
                ),
                incident_id=incident_id,
                run_id=run_id,
                evidence_refs=refs,
                details={
                    "sli_id": sli.id,
                    "service": sli.scope.service,
                    "burn_rate": round(computed_burn, 4),
                    "threshold": effective_threshold,
                    "bad": sli.bad,
                    "total": sli.total,
                    "objective": sli.objective,
                    "window_assumption": window_assumption,
                },
                max_attempts=self.policy.max_delivery_attempts,
            )
            if res.newly_changed:
                self._record_transition_metric(ALERT_INDICATOR_PAGE_BURN, "firing")
            self.dispatch_pending_notifications()
            return res.alert

        cleared = self.store.clear_alert(
            ALERT_INDICATOR_PAGE_BURN,
            entity_key,
            clear_reason=(
                f"SLI burn recovered to {computed_burn:.2f}x (< {effective_threshold:.2f}x threshold)"
            ),
            evidence_refs=refs,
            max_attempts=self.policy.max_delivery_attempts,
        )
        if cleared is not None:
            self._record_transition_metric(ALERT_INDICATOR_PAGE_BURN, "cleared")
            self.dispatch_pending_notifications()
            return cleared.alert
        return None

    def evaluate_worker_and_queue_alert(
        self,
        worker_health: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Alert 2 (14B/R13): Worker stalls or action outbox queue age exceeds threshold."""
        if worker_health.get("worker_status") == "disabled-in-memory":
            return None

        stale_count = int(worker_health.get("workers_stale") or 0)
        active_count = int(worker_health.get("workers_active") or 0)
        pending_count = int(worker_health.get("outbox_pending") or 0)
        leased_count = int(worker_health.get("outbox_leased") or 0)
        oldest_age = worker_health.get("oldest_outbox_age_seconds")
        oldest_id = worker_health.get("oldest_outbox_id")
        stale_ids = list(worker_health.get("stale_worker_ids") or [])

        inst = _instruments_for_current_runtime()
        if inst is not None:
            inst.workers_stale.set(stale_count)
            inst.outbox_oldest_age.set(float(oldest_age) if oldest_age is not None else 0.0)

        queue_aged = (
            oldest_age is not None and float(oldest_age) > float(self.policy.max_queue_age_seconds)
        )
        unserviced_queue = pending_count > 0 and active_count == 0
        worker_stalled = stale_count > 0

        entity_key = "platform:outbox-worker"
        refs: list[str] = [f"worker:{wid}" for wid in stale_ids]
        if oldest_id:
            refs.append(f"outbox:{oldest_id}")

        if worker_stalled or queue_aged or unserviced_queue:
            reasons: list[str] = []
            if worker_stalled:
                reasons.append(
                    f"workers_stale={stale_count} (> {self.policy.worker_stale_seconds}s heartbeat threshold)"
                )
            if queue_aged:
                reasons.append(
                    f"oldest_outbox_age={float(oldest_age):.1f}s (> {self.policy.max_queue_age_seconds}s)"
                )
            if unserviced_queue:
                reasons.append(f"outbox_pending={pending_count} with workers_active=0")
            summary = "; ".join(reasons)
            res = self.store.fire_or_touch_alert(
                rule_code=ALERT_WORKER_STALLED,
                entity_key=entity_key,
                severity=Severity.SEV_2,
                title="Outbox worker stalled or action queue age exceeded threshold",
                condition_summary=summary,
                window_seconds=max(self.policy.worker_stale_seconds, self.policy.max_queue_age_seconds),
                recovery_condition=(
                    f"Active worker heartbeat <= {self.policy.worker_stale_seconds}s and "
                    f"oldest queue item <= {self.policy.max_queue_age_seconds}s"
                ),
                body=f"Platform outbox processing degraded: {summary}.",
                evidence_refs=tuple(refs),
                details={
                    "workers_active": active_count,
                    "workers_stale": stale_count,
                    "stale_worker_ids": stale_ids,
                    "outbox_pending": pending_count,
                    "outbox_leased": leased_count,
                    "oldest_outbox_id": oldest_id,
                    "oldest_outbox_age_seconds": oldest_age,
                },
                max_attempts=self.policy.max_delivery_attempts,
            )
            if res.newly_changed:
                self._record_transition_metric(ALERT_WORKER_STALLED, "firing")
            self.dispatch_pending_notifications()
            return res.alert

        cleared = self.store.clear_alert(
            ALERT_WORKER_STALLED,
            entity_key,
            clear_reason=(
                f"Worker heartbeats healthy (active={active_count}, stale=0) and queue age within bounds"
            ),
            evidence_refs=tuple(refs),
            max_attempts=self.policy.max_delivery_attempts,
        )
        if cleared is not None:
            self._record_transition_metric(ALERT_WORKER_STALLED, "cleared")
            self.dispatch_pending_notifications()
            return cleared.alert
        return None

    def evaluate_self_heal_guard(
        self,
        incident_id: str,
        run_id: str | None,
        target: str,
        guard_trace: GuardTrace | None,
        *,
        evidence_refs: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        """Alert 3a (14B/R13): Safety chain refuses out-of-band action due to self-heal controller."""
        if guard_trace is None:
            return None
        conflict_entry = next(
            (
                g
                for g in guard_trace.guards
                if g.guard_id == "self_heal"
                and g.outcome is GuardOutcome.REFUSE
                and g.reason_code == "CONTROLLER_CONFLICT"
            ),
            None,
        )
        if conflict_entry is None:
            return None
        refs = tuple(dict.fromkeys([*conflict_entry.evidence_refs, *evidence_refs]))
        res = self.store.fire_or_touch_alert(
            rule_code=ALERT_SELF_HEAL_CONFLICT,
            entity_key=f"incident:{incident_id}",
            severity=Severity.SEV_1,
            title=f"Self-healing GitOps controller conflict on {target}",
            condition_summary=conflict_entry.message,
            window_seconds=self.policy.self_heal_window_seconds,
            recovery_condition=(
                "GitOps-synced recovery verified (deployment_synced=true) or incident resolved"
            ),
            body=(
                f"Platform refused out-of-band remediation on {target} because a self-healing "
                f"controller would revert it within {self.policy.self_heal_window_seconds}s: "
                f"{conflict_entry.message}"
            ),
            incident_id=incident_id,
            run_id=run_id,
            evidence_refs=refs,
            details={
                "target": target,
                "guard_id": conflict_entry.guard_id,
                "reason_code": conflict_entry.reason_code,
            },
            max_attempts=self.policy.max_delivery_attempts,
        )
        if res.newly_changed:
            self._record_transition_metric(ALERT_SELF_HEAL_CONFLICT, "firing")
        self.dispatch_pending_notifications()
        return res.alert

    def evaluate_verification_alerts(
        self,
        incident_id: str,
        run_id: str,
        verification: Verification,
        sync_obs: SyncObservation | None,
    ) -> list[dict[str, Any]]:
        """Alert 3b & recovery clearing on independent verification observation."""
        changed: list[dict[str, Any]] = []
        refs = tuple(
            dict.fromkeys(
                [
                    verification.id,
                    *verification.sli_refs,
                    *([verification.sync_ref] if verification.sync_ref else []),
                ]
            )
        )
        # Detect controller revert / sync drift after platform action.
        reverted_by_controller = sync_obs is not None and (
            sync_obs.synced is False
            or (
                sync_obs.applied_sha is not None
                and sync_obs.desired_sha
                and sync_obs.applied_sha != sync_obs.desired_sha
            )
        )
        if reverted_by_controller and sync_obs is not None:
            res = self.store.fire_or_touch_alert(
                rule_code=ALERT_SELF_HEAL_CONFLICT,
                entity_key=f"incident:{incident_id}",
                severity=Severity.SEV_1,
                title=f"Self-healing controller reverted or drifted {sync_obs.target}",
                condition_summary=(
                    f"desired_sha={sync_obs.desired_sha} != applied_sha={sync_obs.applied_sha} "
                    f"(synced={sync_obs.synced})"
                ),
                window_seconds=self.policy.self_heal_window_seconds,
                recovery_condition=(
                    "Controller synced to desired Git revision and recovery hold verified"
                ),
                body=(
                    f"Controller sync observation for {sync_obs.target} indicates revert/drift "
                    f"(desired {sync_obs.desired_sha}, applied {sync_obs.applied_sha})."
                ),
                incident_id=incident_id,
                run_id=run_id,
                evidence_refs=refs,
                details={
                    "target": sync_obs.target,
                    "desired_sha": sync_obs.desired_sha,
                    "applied_sha": sync_obs.applied_sha,
                    "synced": sync_obs.synced,
                },
                max_attempts=self.policy.max_delivery_attempts,
            )
            if res.newly_changed:
                self._record_transition_metric(ALERT_SELF_HEAL_CONFLICT, "firing")
            changed.append(res.alert)

        if (
            verification.disposition is VerificationDisposition.PASS
            and verification.cause_removed is True
            and verification.symptom_resolved is True
        ):
            c_burn = self.store.clear_alert(
                ALERT_INDICATOR_PAGE_BURN,
                f"incident:{incident_id}",
                clear_reason=f"Independent verification {verification.id} passed across hold window",
                evidence_refs=refs,
                max_attempts=self.policy.max_delivery_attempts,
            )
            if c_burn is not None:
                self._record_transition_metric(ALERT_INDICATOR_PAGE_BURN, "cleared")
                changed.append(c_burn.alert)

            if sync_obs is None or sync_obs.synced is True:
                c_sh = self.store.clear_alert(
                    ALERT_SELF_HEAL_CONFLICT,
                    f"incident:{incident_id}",
                    clear_reason=f"GitOps sync and symptom recovery verified ({verification.id})",
                    evidence_refs=refs,
                    max_attempts=self.policy.max_delivery_attempts,
                )
                if c_sh is not None:
                    self._record_transition_metric(ALERT_SELF_HEAL_CONFLICT, "cleared")
                    changed.append(c_sh.alert)

        if changed:
            self.dispatch_pending_notifications()
        return changed

    def clear_incident_alerts_on_closure(self, incident_id: str, verified_ref: str) -> None:
        """Clear any remaining incident-scoped alerts when human closes verified incident."""
        any_cleared = False
        for code in (ALERT_INDICATOR_PAGE_BURN, ALERT_SELF_HEAL_CONFLICT):
            res = self.store.clear_alert(
                code,
                f"incident:{incident_id}",
                clear_reason=f"Incident closed by authorized human with {verified_ref}",
                evidence_refs=(verified_ref,),
                max_attempts=self.policy.max_delivery_attempts,
            )
            if res is not None:
                self._record_transition_metric(code, "cleared")
                any_cleared = True
        if any_cleared:
            self.dispatch_pending_notifications()

    def evaluate_deadman_alert(self, deadman_status: dict[str, Any]) -> dict[str, Any] | None:
        """Evaluate independent dead-man monitor freshness and probe status."""
        status = str(deadman_status.get("status") or "unmonitored")
        inst = _instruments_for_current_runtime()
        if status in ("disabled-in-memory", "unmonitored"):
            if inst is not None:
                inst.deadman_healthy.set(0)
            return None

        is_healthy = status == "healthy" and not bool(deadman_status.get("stale"))
        if inst is not None:
            inst.deadman_healthy.set(1 if is_healthy else 0)

        entity_key = "platform:deadman"
        monitor_ref = f"deadman:{deadman_status.get('monitor_id', 'default')}"
        if not is_healthy:
            age_s = deadman_status.get("age_seconds")
            cond = (
                f"deadman_status={status}, age_seconds={age_s}, "
                f"api_ok={deadman_status.get('api_ok')}, store_ok={deadman_status.get('store_ok')}, "
                f"workers_ok={deadman_status.get('workers_ok')}, "
                f"collector_ok={deadman_status.get('collector_ok')}"
            )
            res = self.store.fire_or_touch_alert(
                rule_code=ALERT_PLATFORM_DEADMAN,
                entity_key=entity_key,
                severity=Severity.SEV_1 if status in ("critical", "stale") else Severity.SEV_2,
                title=f"Dead-man monitor reported {status} platform state",
                condition_summary=cond,
                window_seconds=self.policy.deadman_stale_seconds,
                recovery_condition=(
                    f"Dead-man heartbeat <= {self.policy.deadman_stale_seconds}s with healthy probes"
                ),
                body=f"Independent dead-man monitor detected degraded/unreachable platform state: {cond}",
                evidence_refs=(monitor_ref,),
                details=dict(deadman_status),
                max_attempts=self.policy.max_delivery_attempts,
            )
            if res.newly_changed:
                self._record_transition_metric(ALERT_PLATFORM_DEADMAN, "firing")
            self.dispatch_pending_notifications()
            return res.alert

        cleared = self.store.clear_alert(
            ALERT_PLATFORM_DEADMAN,
            entity_key,
            clear_reason="Independent dead-man monitor probes healthy and heartbeat fresh",
            evidence_refs=(monitor_ref,),
            max_attempts=self.policy.max_delivery_attempts,
        )
        if cleared is not None:
            self._record_transition_metric(ALERT_PLATFORM_DEADMAN, "cleared")
            self.dispatch_pending_notifications()
            return cleared.alert
        return None

    def compute_platform_slo(self) -> dict[str, Any]:
        """Compute R13 platform meta-SLO from live API operation metrics and Tahmid's SLO helpers."""
        load_policy, _ = _load_domain_slo_helpers()
        objective = self.policy.platform_slo_objective
        if load_policy is not None:
            loaded = load_policy({"objective": objective}, "cha-bagan-platform")
            objective = float(loaded["objective"])

        good = 0
        bad = 0
        reg = telemetry().prom_registry
        if reg is not None:
            for metric in reg.collect():
                if metric.name != "cha_bagan_operations":
                    continue
                for sample in metric.samples:
                    if sample.name != "cha_bagan_operations_total":
                        continue
                    if sample.labels.get("component") != "api":
                        continue
                    outcome = sample.labels.get("outcome", "")
                    count = int(sample.value)
                    if outcome in ("5xx", "error"):
                        bad += count
                    else:
                        good += count

        total = good + bad
        burn_val = compute_burn_factor(bad, total, objective) if total > 0 else 0.0
        sli_ratio = (good / total) if total > 0 else None
        allowed_bad = total * (1.0 - objective) if total > 0 else None
        remaining_ratio = (
            max(0.0, (allowed_bad - bad) / allowed_bad)
            if (allowed_bad is not None and allowed_bad > 0)
            else (1.0 if total > 0 and bad == 0 else None)
        )

        inst = _instruments_for_current_runtime()
        if inst is not None:
            inst.platform_burn.set(float(burn_val or 0.0))
            inst.platform_budget_remaining.set(
                float(remaining_ratio) if remaining_ratio is not None else 1.0
            )

        return {
            "service": "cha-bagan-platform",
            "objective": objective,
            "good_requests": good,
            "bad_requests": bad,
            "total_requests": total,
            "availability_sli": round(sli_ratio, 6) if sli_ratio is not None else None,
            "burn_rate": round(float(burn_val), 4) if burn_val is not None else None,
            "page_threshold": self.policy.page_burn_threshold,
            "budget_remaining_ratio": (
                round(remaining_ratio, 6) if remaining_ratio is not None else None
            ),
            "status": (
                "no-traffic"
                if total == 0
                else (
                    "burning"
                    if (burn_val or 0.0) >= self.policy.page_burn_threshold
                    else "healthy"
                )
            ),
        }

    def evaluate_platform_health(
        self,
        worker_health: dict[str, Any],
    ) -> dict[str, Any]:
        """Run worker, queue-age, dead-man, retry dispatch, and platform meta-SLO checks."""
        self.evaluate_worker_and_queue_alert(worker_health)
        deadman = self.store.get_deadman_status(self.policy.deadman_stale_seconds)
        self.evaluate_deadman_alert(deadman)
        self.dispatch_pending_notifications()
        self._sync_active_gauges()
        return {
            "active_alerts": self.store.list_alerts(status="active", limit=100),
            "alert_summary": self.store.get_alert_summary(),
            "deadman": deadman,
            "platform_slo": self.compute_platform_slo(),
        }
