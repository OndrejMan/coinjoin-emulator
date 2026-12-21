"""Per-run Kubernetes changes, applied after resolving the scenario's size tier."""

import json
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path

from manager.resources import ContainerResources, pod_resources

# Quota totals in the Lab use integer millicores and bytes.
_MAX_SAFE = 2**53 - 1


def resolve(text: str, defaults: dict[str, ContainerResources]) -> dict[str, ContainerResources]:
    """Keep every unspecified field, including the original limits, independent."""
    overrides = json.loads(text)
    if not isinstance(overrides, dict):
        raise ValueError("pod resources must be an object keyed by role")
    resolved = defaults.copy()
    for role, fields in overrides.items():
        if role not in defaults:
            raise ValueError(f"unknown or inactive pod role: {role}")
        if not isinstance(fields, dict) or not fields:
            raise ValueError(f"{role} requires at least one resource setting")
        allowed = asdict(defaults[role])
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"unknown pod resource: {role}.{key}")
            if key.startswith("cpu_"):
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                        or not 0 < value <= _MAX_SAFE // 1000
                        or Decimal(str(value)) * 1000 % 1):
                    raise ValueError(f"{role}.{key} requires positive CPU cores in steps of 0.001")
            elif isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= _MAX_SAFE // 2**20:
                raise ValueError(f"{role}.{key} must be a positive whole number of MiB")
        updated = replace(defaults[role], **fields)
        if updated.cpu_request > updated.cpu_limit or updated.memory_request_mib > updated.memory_limit_mib:
            raise ValueError(f"{role}: resource request exceeds limit")
        resolved[role] = updated
    return resolved


def record(directory: str, profiles: dict[str, ContainerResources]) -> None:
    """Save effective per-pod quantities without changing the scenario or its hash."""
    path = Path(directory) / "pod_resources.json"
    with path.open("x", encoding="utf-8") as output:
        json.dump({role: pod_resources(profile) for role, profile in profiles.items()}, output, indent=2, sort_keys=True)
