"""System and deterministic simulation clocks (Contract §2, §5, §9)."""

from datetime import datetime, timedelta, timezone
import time

from backend.contracts.common import RunContext


def _parse_rfc3339(value: str) -> datetime:
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SystemClock:
    """Production physical clock; event time follows RunContext.as_of."""

    def __init__(self) -> None:
        self._start_mono = time.monotonic()

    def now_utc(self) -> str:
        return _format_rfc3339(datetime.now(timezone.utc))

    def monotonic_elapsed(self) -> float:
        return time.monotonic() - self._start_mono

    def event_now(self, context: RunContext) -> str:
        return _format_rfc3339(_parse_rfc3339(context.as_of))

    def offset_to_event_time(self, window_start: str, offset_s: int) -> str:
        base = _parse_rfc3339(window_start)
        return _format_rfc3339(base + timedelta(seconds=offset_s))


class SimulationClock:
    """Deterministic virtual clock separating physical/store time from event time."""

    def __init__(
        self,
        physical_start: str = "2026-12-04T00:00:00Z",
        event_start: str | None = None,
    ) -> None:
        self._physical_dt = _parse_rfc3339(physical_start)
        self._event_dt = _parse_rfc3339(event_start) if event_start else None
        self._monotonic_s = 0.0

    def advance_physical(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("Cannot move physical clock backwards.")
        self._physical_dt += timedelta(seconds=seconds)
        self._monotonic_s += seconds

    def advance_event(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("Cannot move simulation event clock backwards.")
        if self._event_dt is None:
            raise ValueError("Simulation event_start was not configured.")
        self._event_dt += timedelta(seconds=seconds)

    def now_utc(self) -> str:
        return _format_rfc3339(self._physical_dt)

    def monotonic_elapsed(self) -> float:
        return self._monotonic_s

    def event_now(self, context: RunContext) -> str:
        if self._event_dt is not None:
            return _format_rfc3339(self._event_dt)
        return _format_rfc3339(_parse_rfc3339(context.as_of))

    def offset_to_event_time(self, window_start: str, offset_s: int) -> str:
        base = _parse_rfc3339(window_start)
        return _format_rfc3339(base + timedelta(seconds=offset_s))
