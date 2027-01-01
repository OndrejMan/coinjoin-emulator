"""Engine pod sizes shared with the pipeline's offline quota planner."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Self

from manager import wasabi_versions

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
    def for_role(
        cls, role: str, *, client_count: int | None = None, separate_coordinator: bool = True, has_backend: bool = True
    ) -> Self:
        """Resolve the role once so reservation and launch use the same values."""
        profile = _MODEL["containers"][role]
        if small := profile.get("small_run" if separate_coordinator else "integrated_small_run"):
            if client_count is None:
                raise ValueError(f"{role} requires the scenario's client count")
            if client_count <= small["max_clients"]:
                profile = profile | small
            elif separate_coordinator and has_backend and client_count <= _MODEL["wasabi_26_memory_max_clients"]:
                # The 2.6 layout needs the larger CPU budget before it needs more RAM.
                profile = profile | {"memory_mib": small["memory_mib"]}
        cpu = profile["cpu"]
        memory = profile["memory_mib"]
        return cls(
            cpu_request=cpu,
            cpu_limit=profile.get("cpu_limit", cpu * cls.__LIMIT_MULTIPLIER),
            memory_request_mib=memory,
            memory_limit_mib=memory * cls.__LIMIT_MULTIPLIER,
        )


def pod_resources(resources: ContainerResources) -> dict[str, dict[str, float | str]]:
    """Use exactly the same Kubernetes quantities for the driver and the offline export."""
    return {
        "requests": {"cpu": resources.cpu_request, "memory": f"{resources.memory_request_mib}Mi"},
        "limits": {"cpu": resources.cpu_limit, "memory": f"{resources.memory_limit_mib}Mi"},
    }


def export_profiles() -> dict[str, object]:
    """Resolve both sides of each size boundary without loading a container driver."""
    tiers = {"small_run": True, "integrated_small_run": False}
    containers = {}
    for role, profile in _MODEL["containers"].items():
        boundaries = [profile[k]["max_clients"] for k in tiers if k in profile]
        default_count = max([_MODEL["wasabi_26_memory_max_clients"], *boundaries]) + 1
        containers[role] = {
            "node_ports": profile["node_ports"],
            **pod_resources(ContainerResources.for_role(role, client_count=default_count)),
        }
        for key, separate in tiers.items():
            if key in profile:
                maximum = profile[key]["max_clients"]
                resolved = ContainerResources.for_role(role, client_count=maximum, separate_coordinator=separate)
                containers[role][key] = {"max_clients": maximum, **pod_resources(resolved)}

    # Ordered from the most recent version down to the default for older wallets.
    versions = [
        wasabi_versions.LATEST,
        wasabi_versions.FIRST_COORDINATOR,
        wasabi_versions.FIRST_STANDARD_CLIENT,
        "0",
    ]
    return {
        "schema_version": 3,
        "wasabi_26_memory_max_clients": _MODEL["wasabi_26_memory_max_clients"],
        "containers": containers,
        "wasabi_versions": [
            {
                "since": version,
                "client": wasabi_versions.client_resource_role(version),
                "backend": wasabi_versions.has_backend(version),
                "coordinator": wasabi_versions.has_coordinator(version),
            }
            for version in versions
        ],
    }


if __name__ == "__main__":
    print(json.dumps(export_profiles(), indent=2))
