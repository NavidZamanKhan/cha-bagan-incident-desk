"""Thin bridge binding Tahmid's canonical normalize_requests and evaluate_sli.

Preserves all exclusions, counterfactuals, four burn tiers, error budget, and
`None` (`null`) unknown-window / unavailable-population fields verbatim.
"""

from __future__ import annotations

import importlib
from typing import Any


def build_signals_sli_callables() -> tuple[Any, Any] | None:
    """Return canonical `(normalize_requests, evaluate_sli)` when available."""
    try:
        norm_mod = importlib.import_module("backend.adapters.telemetry.normalize")
        eval_mod = importlib.import_module("backend.domain.signals.evaluation")
        return norm_mod.normalize_requests, eval_mod.evaluate_sli
    except (ImportError, AttributeError):
        return None
