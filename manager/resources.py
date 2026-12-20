"""Engine pod sizes shared with the pipeline's offline quota planner."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Self

_MODEL = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
if _MODEL["schema_version"] != 2:
    raise ValueError("Unsupported emulator resource model version")


@dataclass(frozen=True, slots=True, kw_only=True)
class ContainerResources:
    """Resolved requests and limits for one container, in CPU cores and MiB."""

    cpu_request: float
    cpu_limit: float
    memory_request_mib: int
    memory_limit_mib: float

    __LIMIT_MULTIPLIER: ClassVar[float] = _MODEL["kubernetes_limit_multiplier"]

    @classmethod
    def for_role(cls, role: str, *, client_count: int | None = None) -> Self:
        """Resolve the role once so reservation and launch use the same values."""
        profile = _MODEL["containers"][role]
        cpu = profile["cpu"]
        memory = profile["memory_mib"]
        cpu_limit = profile.get("cpu_limit", cpu * cls.__LIMIT_MULTIPLIER)
        if small := profile.get("small_run"):
            if client_count is None:
                raise ValueError(f"{role} requires the scenario's client count")
            if client_count <= small["max_clients"]:
                cpu_limit = small["cpu_limit"]
        return cls(
            cpu_request=cpu,
            cpu_limit=cpu_limit,
            memory_request_mib=memory,
            memory_limit_mib=memory * cls.__LIMIT_MULTIPLIER,
        )
