"""Engine pod sizes shared with the pipeline's offline quota planner."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, NotRequired, Self, TypedDict

from manager import wasabi_versions


class _ResourceValues(TypedDict):
    cpu: float
    memory_mib: int
    cpu_limit: NotRequired[float]


def _validate_profile(role: str, profile: dict[str, object]) -> None:
    versions = profile.get("versions")
    if not isinstance(versions, list) or not versions or not all(isinstance(v, str) and v for v in versions):
        raise ValueError(f"{role}: versions must be a non-empty list of version strings")
    maximum = profile.get("max_clients")
    if not isinstance(maximum, int) or isinstance(maximum, bool) or maximum < 1:
        raise ValueError(f"{role}: max_clients must be a positive integer")
    unknown = profile.keys() - {"versions", "max_clients", "cpu", "cpu_limit", "memory_mib"}
    if unknown:
        raise ValueError(f"{role}: unknown profile fields: {sorted(unknown)}")


_MODEL = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
if _MODEL["schema_version"] != 3:
    raise ValueError("Unsupported emulator resource model version")
for _role, _base in _MODEL["containers"].items():
    for _profile in _base.get("profiles", []):
        _validate_profile(_role, _profile)


@dataclass(frozen=True, slots=True, kw_only=True)
class ContainerResources:
    """Resolved requests and limits for one container, in CPU cores and MiB."""

    cpu_request: float
    cpu_limit: float
    memory_request_mib: int
    memory_limit_mib: float

    __LIMIT_MULTIPLIER: ClassVar[float] = _MODEL["kubernetes_limit_multiplier"]

    @classmethod
    def for_role(cls, role: str, *, version: str | None = None, client_count: int | None = None) -> Self:
        """Use the first matching profile for the shared Wasabi service version, if any."""
        base = _MODEL["containers"][role]
        for profile in base.get("profiles", []):
            if version not in profile["versions"]:
                continue
            if client_count is None:
                raise ValueError(f"{role} requires the scenario's client count")
            if client_count <= profile["max_clients"]:
                return cls.from_profile(base | profile)
        return cls.from_profile(base)

    @classmethod
    def from_profile(cls, profile: _ResourceValues) -> Self:
        """Compute implicit limits only after applying the selected fields."""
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
    containers = {}
    for role, base in _MODEL["containers"].items():
        containers[role] = {
            "node_ports": base["node_ports"],
            **pod_resources(ContainerResources.from_profile(base)),
            "profiles": [
                {
                    "versions": profile["versions"],
                    "max_clients": profile["max_clients"],
                    **pod_resources(ContainerResources.from_profile(base | profile)),
                }
                for profile in base.get("profiles", [])
            ],
        }

    # Ordered from the most recent version down to the default for older wallets.
    versions = [
        wasabi_versions.LATEST,
        wasabi_versions.FIRST_COORDINATOR,
        wasabi_versions.FIRST_STANDARD_CLIENT,
        "0",
    ]
    return {
        "schema_version": 4,
        "containers": containers,
        "wasabi_versions": [
            {
                "since": version,
                "service_version": wasabi_versions.get_backend_version(
                    wasabi_versions.detect_backend_architecture({version})
                ),
                "client": wasabi_versions.client_resource_role(version),
                "backend": wasabi_versions.has_backend(version),
                "coordinator": wasabi_versions.has_coordinator(version),
            }
            for version in versions
        ],
    }


if __name__ == "__main__":
    print(json.dumps(export_profiles(), indent=2))
