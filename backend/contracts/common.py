"""Common value objects, RunContext, Result/Gap, Page, and ErrorBody."""

from dataclasses import dataclass, field
from typing import Generic, TypeVar

from backend.contracts.enums import ActorRole, ClockMode, ErrorCode, RunReading, RunStatus

T = TypeVar("T")


@dataclass(frozen=True)
class TimeWindow:
    """Half-open UTC RFC3339 interval [start, end) with optional step_s."""

    start: str
    end: str
    step_s: int | None = None


@dataclass(frozen=True)
class Scope:
    """Run-scoped query and incident target dimensions."""

    environment: str
    service: str | None = None
    route: str | None = None
    merchant: str | None = None
    pod: str | None = None
    reporter: str | None = None
    cluster: str | None = None
    subset: str | None = None


@dataclass(frozen=True)
class Actor:
    """Trusted session-bound actor identity."""

    subject: str
    role: ActorRole


@dataclass(frozen=True)
class RunContext:
    """Execution context passed across all 10 core-owned ports."""

    run_id: str
    scope: Scope
    as_of: str
    config_version: str
    adapter_profile: str
    correlation_id: str
    deadline_s: float | None = None


@dataclass(frozen=True)
class Run:
    """Dataset replay or live monitoring run metadata."""

    id: str
    dataset_ref: str
    reading: RunReading
    source_hash: str
    clock_mode: ClockMode
    original_window: TimeWindow
    mapped_window: TimeWindow
    adapter_profile: str
    config_version: str
    status: RunStatus
    seed: int | None = None


@dataclass(frozen=True)
class Gap:
    """Explicit source/query gap returned instead of collapsing failure to empty."""

    code: str
    source: str
    retryable: bool
    detail: str
    watermark: str | None = None


@dataclass(frozen=True)
class Result(Generic[T]):
    """Explicit ok(value) or gap(Gap) container for all outbound ports."""

    value: T | None = None
    gap: Gap | None = None
    _has_value: bool = field(default=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._has_value and self.gap is not None:
            raise ValueError("Result cannot hold both a value and a gap.")
        if not self._has_value and self.gap is None:
            if self.value is not None:
                object.__setattr__(self, "_has_value", True)
            else:
                raise ValueError("Result must hold either a value or a gap.")

    @classmethod
    def ok(cls, value: T) -> "Result[T]":
        """Construct a successful Result (value may be empty or None)."""
        return cls(value=value, gap=None, _has_value=True)

    @classmethod
    def from_gap(cls, gap: Gap) -> "Result[T]":
        """Construct a failed/degraded Result carrying an explicit Gap."""
        return cls(value=None, gap=gap, _has_value=False)

    @property
    def is_ok(self) -> bool:
        return self._has_value and self.gap is None

    @property
    def is_gap(self) -> bool:
        return self.gap is not None


@dataclass(frozen=True)
class Page(Generic[T]):
    """Cursor-paginated collection."""

    items: tuple[T, ...]
    next_cursor: str | None = None


@dataclass(frozen=True)
class ErrorBody:
    """Canonical HTTP/command error body (Contract §5)."""

    error: ErrorCode | str
    message: str
    detail: str
