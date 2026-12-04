"""Thin `slo.yaml` configuration I/O helper without duplicating domain policy logic.

Loads raw YAML mapping from an explicit path or `CHA_BAGAN_SLO_CONFIG_PATH` and
passes the dictionary untouched into Tahmid's `load_slo_policy` and `evaluate_guards`.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

from backend.contracts import canonical_payload_digest


def load_raw_slo_config(path: Path | str | None = None) -> tuple[dict[str, Any], str]:
    """Return `(raw_policy_dict, config_version)` from `slo.yaml` or `({}, 'contract-v0.1')`."""
    configured = path if path is not None else os.getenv("CHA_BAGAN_SLO_CONFIG_PATH")
    if not configured:
        return {}, "contract-v0.1"
    target = Path(configured)
    raw_text = target.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw_text)
    if parsed is None:
        return {}, "contract-v0.1"
    if not isinstance(parsed, dict):
        raise ValueError("SLO configuration file must contain a top-level YAML mapping")
    explicit_ver = parsed.get("config_version")
    version = (
        str(explicit_ver)
        if explicit_ver
        else f"slo-{canonical_payload_digest(parsed)[:12]}"
    )
    return dict(parsed), version
