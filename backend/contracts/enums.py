"""Shared wire and core enums for Cha-Bagan Incident Desk (Contract v0.1 Rev 2)."""

from enum import Enum


class LifecycleState(str, Enum):
    """Authoritative incident lifecycle states (Contract §4)."""

    DETECTED = "DETECTED"
    ATTRIBUTING = "ATTRIBUTING"
    ATTRIBUTED = "ATTRIBUTED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    PLANNING = "PLANNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    EXECUTING = "EXECUTING"
    VERIFYING = "VERIFYING"
    RESOLVED = "RESOLVED"
    ESCALATED = "ESCALATED"


class ProcessingStatus(str, Enum):
    """Independent background processing status (Contract §4)."""

    QUEUED = "queued"
    RUNNING = "running"
    DEGRADED = "degraded"
    FAILED = "failed"
    COMPLETED = "completed"


class HumanDecisionState(str, Enum):
    """Independent human decision state (Contract §4)."""

    PENDING = "pending"
    CONFIRMED = "confirmed"
    EDITED = "edited"
    REJECTED = "rejected"
    TAKEN_OVER = "taken_over"


class AutonomyLevel(str, Enum):
    """Agent autonomy levels (Contract §2, §9)."""

    L0 = "L0"
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"


class Severity(str, Enum):
    """Measured customer-impact severity labels (Contract §2, §5)."""

    SEV_1 = "SEV-1"
    SEV_2 = "SEV-2"
    SEV_3 = "SEV-3"
    UNATTRIBUTED = "UNATTRIBUTED"


class RunReading(str, Enum):
    """Dataset reading provenance (Contract §5)."""

    PART1 = "part1"
    CORRECTED = "corrected"
    ADVANCED = "advanced"
    FAULT = "fault"
    SUPPLEMENT = "supplement"


class RunStatus(str, Enum):
    """Replay or live run execution status."""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    DEGRADED = "degraded"
    FAILED = "failed"


class ClockMode(str, Enum):
    """Run clock mode (Contract §2, §5)."""

    REPLAY = "replay"
    LIVE = "live"


class ChangeSource(str, Enum):
    """Normalized configuration change sources (Contract §5)."""

    GIT = "git"
    GITOPS = "gitops"
    K8S_AUDIT = "k8s_audit"
    FEATURE_FLAG = "feature_flag"


class ChangeEffectKind(str, Enum):
    """Change-event effect classification (Contract §5 Rev 2)."""

    MUTATION = "mutation"
    RECONCILIATION = "reconciliation"
    READ_ONLY = "read_only"
    UNKNOWN = "unknown"


class SliMethod(str, Enum):
    """SLI evaluation method (Contract §5)."""

    OCCURRENCES = "occurrences"
    TIMESLICES = "timeslices"


class BudgetBasis(str, Enum):
    """Error budget measurement basis (Contract §5)."""

    MEASURED = "measured"
    PARTIAL = "partial"
    PROJECTED = "projected"


class IdempotencyClass(str, Enum):
    """Action idempotency classification (Contract §5)."""

    IDEMPOTENT = "idempotent"
    NON_IDEMPOTENT = "non_idempotent"
    IRREVERSIBLE = "irreversible"


class RecoveryLadder(str, Enum):
    """Recovery ladder categories (Contract §5)."""

    RETRY_WITH_BACKOFF = "retry_with_backoff"
    REFRESH = "refresh"
    CIRCUIT_BREAK = "circuit_break"
    FALL_BACK = "fall_back"
    ROLL_BACK = "roll_back"
    QUARANTINE = "quarantine"
    ESCALATE = "escalate"


class ActionOperation(str, Enum):
    """Concrete executor and review operations (Contract §5, §6)."""

    RETRY_WITH_BACKOFF = "retry_with_backoff"
    REFRESH = "refresh"
    CIRCUIT_BREAK = "circuit_break"
    FALL_BACK = "fall_back"
    ROLL_BACK = "roll_back"
    QUARANTINE = "quarantine"
    ESCALATE = "escalate"
    OPEN_REVERT_PR = "open_revert_pr"
    APPLY_SIMULATED_ACTION = "apply_simulated_action"
    REQUEST_REVIEW = "request_review"


class GuardOutcome(str, Enum):
    """Safety guard evaluation outcome (Contract §5)."""

    PASS = "pass"
    HOLD = "hold"
    REFUSE = "refuse"


class DataQuality(str, Enum):
    """Measurement and evidence quality indicator (Contract §5)."""

    MEASURED = "measured"
    PARTIAL = "partial"
    PROJECTED = "projected"
    UNAVAILABLE = "unavailable"


class EvidenceKind(str, Enum):
    """Normalized evidence record kinds (Contract §5)."""

    REQUEST = "request"
    METRIC = "metric"
    LOG = "log"
    SPAN = "span"
    CHANGE = "change"
    CONTROLLER = "controller"
    OPERATOR = "operator"


class JoinMethod(str, Enum):
    """Evidence join provenance method (Contract §5 Rev 2)."""

    EXACT = "exact"
    AGGREGATE = "aggregate"
    TEMPORAL_SEMANTIC = "temporal_semantic"


class GraphNodeKind(str, Enum):
    """Dependency graph node kinds (Contract §5 Rev 2)."""

    SERVICE = "service"
    WORKLOAD = "workload"
    ROUTE = "route"
    REPLICA = "replica"
    CONFIGURATION = "configuration"
    UNKNOWN = "unknown"


class GraphEdgeRelation(str, Enum):
    """Dependency graph edge relations (Contract §5 Rev 2)."""

    CALLS = "calls"
    ROUTES_TO = "routes_to"
    CONTAINS = "contains"
    CONFIGURES = "configures"
    DEPENDS_ON = "depends_on"


class GraphEdgeBasis(str, Enum):
    """Dependency graph edge basis (Contract §5 Rev 2)."""

    OBSERVED = "observed"
    DECLARED = "declared"
    INFERRED = "inferred"


class AttributionDecision(str, Enum):
    """Causal attribution decision state (Contract §5 Rev 2)."""

    PROPOSED = "proposed"
    CONFIRMED = "confirmed"
    ABSTAINED = "abstained"


class ApprovalDecisionKind(str, Enum):
    """Human approval action types (Contract §5)."""

    APPROVE = "approve"
    EDIT = "edit"
    REJECT = "reject"
    ESCALATE = "escalate"


class ApprovalState(str, Enum):
    """Plan approval state."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EDITED = "edited"
    EXPIRED = "expired"
    NOT_REQUIRED = "not_required"


class ReceiptStatus(str, Enum):
    """Command and effect execution receipt status (Contract §5)."""

    PENDING = "pending"
    APPLIED = "applied"
    REFUSED = "refused"
    FAILED = "failed"
    UNKNOWN = "unknown"
    COMPENSATED = "compensated"


class VerificationDisposition(str, Enum):
    """Post-action recovery verification disposition (Contract §5)."""

    PASS = "pass"
    HOLD = "hold"
    FAIL = "fail"
    UNKNOWN = "unknown"


class ActorRole(str, Enum):
    """Session-bound operational roles (Contract §5)."""

    SRE_ON_CALL = "sre_on_call"
    SRE_LEAD = "sre_lead"
    MESH_OWNER = "mesh_owner"
    SERVICE_OWNER = "service_owner"
    MANAGER = "manager"
    AGENT = "agent"
    SYSTEM = "system"


class EventType(str, Enum):
    """Canonical event types (Contract §5, §9)."""

    # Core §9 events
    INCIDENT_DETECTED = "incident_detected"
    INDICATOR_COMPUTED = "indicator_computed"
    CAUSE_ATTRIBUTED = "cause_attributed"
    CAUSE_DECLINED = "cause_declined"
    SEVERITY_CHANGED = "severity_changed"
    PLAN_PROPOSED = "plan_proposed"
    APPROVAL_REQUESTED = "approval_requested"
    ACTION_EXECUTED = "action_executed"
    ACTION_REPLAYED = "action_replayed"
    ACTION_REFUSED = "action_refused"
    RECOVERY_VERIFIED = "recovery_verified"
    INCIDENT_RESOLVED = "incident_resolved"
    INCIDENT_ESCALATED = "incident_escalated"
    # Additional §5 events
    STAGE_STOPPED = "stage_stopped"
    EVIDENCE_LINKED = "evidence_linked"
    GUARD_REJECTED = "guard_rejected"
    AGENT_STEP_RECORDED = "agent_step_recorded"
    ATTRIBUTION_CORRECTED = "attribution_corrected"
    PLAN_EDITED = "plan_edited"
    APPROVAL_DECIDED = "approval_decided"
    COMMAND_QUEUED = "command_queued"
    SAGA_STEP_COMPLETED = "saga_step_completed"
    SAGA_COMPENSATED = "saga_compensated"
    VERIFICATION_FAILED = "verification_failed"
    CONTROL_CHANGED = "control_changed"
    INCIDENT_REOPENED = "incident_reopened"
    OPERATOR_RESUMED = "operator_resumed"
    CORRECTION_REUSED = "correction_reused"
    ALERT_FIRED = "alert_fired"
    ALERT_CLEARED = "alert_cleared"


class ErrorCode(str, Enum):
    """Canonical HTTP / command error codes (Contract §5)."""

    INVALID_FIELD = "INVALID_FIELD"
    UNKNOWN_ENTITY = "UNKNOWN_ENTITY"
    FORBIDDEN = "FORBIDDEN"
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    RECENT_HUMAN_CHANGE = "RECENT_HUMAN_CHANGE"
    EMERGENCY_HOLD = "EMERGENCY_HOLD"
    CONTROLLER_CONFLICT = "CONTROLLER_CONFLICT"
    SYNC_WINDOW = "SYNC_WINDOW"
    INVALID_TRANSITION = "INVALID_TRANSITION"
    STALE_VERSION = "STALE_VERSION"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    VERIFICATION_REQUIRED = "VERIFICATION_REQUIRED"
    SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
    STORE_UNAVAILABLE = "STORE_UNAVAILABLE"
