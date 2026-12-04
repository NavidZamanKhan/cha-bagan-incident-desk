from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime

    @property
    def seconds(self) -> float:
        return (self.end - self.start).total_seconds()


@dataclass(frozen=True)
class RequestObservation:
    id: str
    timestamp: datetime
    route: str
    service: str
    outcome: str  
    attempt_number: int
    is_canary: bool
    mesh_rejected: bool
    latency_ms: int | None

    @property
    def is_error(self) -> bool:
        return self.outcome != "success"

@dataclass(frozen=True)
class ScenarioData:
    scenario: str
    title: str
    reading: str  
    window: Window
    requests: list[RequestObservation]
    metric_series: list[dict[str, Any]] = field(default_factory=list)
    log_lines: list[dict[str, Any]] = field(default_factory=list)
    trace_spans: list[dict[str, Any]] = field(default_factory=list)
    config_revisions: list[dict[str, Any]] = field(default_factory=list)
    context: dict[str, Any] = field(default_factory=dict)
