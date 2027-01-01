"""Wasabi versions, client roles and shared services for a scenario.

A version is a directory under ``containers/wasabi-clients``: a release number such as
``2.0.4.1`` or ``2.6.0``, or ``latest``, which the image build resolves to the newest
upstream release. Plain string comparison put "2.10" before "2.6", so versions are
compared as number tuples, and ``latest`` sorts after every numbered release.
"""

import math
from enum import Enum

LATEST = "latest"
# Only these clients expose anonScoreTarget in getwalletinfo.
RPC_TARGET_VERSIONS = ("2.6.0", LATEST)
FIRST_STANDARD_CLIENT = "2.0.4"
FIRST_COORDINATOR = "2.6.0"
# Upstream removed the separate backend in 2.7: clients read block filters from the
# node and talk only to the coordinator.
FIRST_WITHOUT_BACKEND = "2.7.0"


def version_key(version: str) -> tuple[float, ...]:
    """Return a sort key for a Wasabi version; ``latest`` is the largest."""
    if version == LATEST:
        return (math.inf,)
    try:
        return tuple(float(int(part)) for part in version.split("."))
    except ValueError as error:
        raise ValueError(f"unknown Wasabi version {version!r}: expected X.Y.Z or {LATEST!r}") from error


def version_at_least(version: str, minimum: str) -> bool:
    return version_key(version) >= version_key(minimum)


def version_below(version: str, limit: str) -> bool:
    return version_key(version) < version_key(limit)


def has_backend(version: str) -> bool:
    """Whether this client version needs the separate Wasabi backend."""
    return version_below(version, FIRST_WITHOUT_BACKEND)


def has_coordinator(version: str) -> bool:
    """Whether this client needs a separate coordinator pod."""
    return version_at_least(version, FIRST_COORDINATOR)


def client_resource_role(version: str) -> str:
    """Choose the wallet profile used by both the engine and the offline planner."""
    return "wasabi-client-legacy" if version_below(version, FIRST_STANDARD_CLIENT) else "wasabi-client"


class BackendArchitecture(Enum):
    LEGACY = "legacy"
    SPLIT = "split"
    # 2.7 and later: a coordinator and no backend.
    COORDINATOR_ONLY = "coordinator-only"


BACKEND_VERSION_MAP: dict[BackendArchitecture, str] = {
    BackendArchitecture.LEGACY: "2.0.4",
    BackendArchitecture.SPLIT: "2.6.0",
    BackendArchitecture.COORDINATOR_ONLY: LATEST,
}


def detect_backend_architecture(versions: set[str]) -> BackendArchitecture:
    """Select the shared services from all wallet, distributor and default versions."""
    without_backend = {version for version in versions if not has_backend(version)}
    if without_backend:
        if without_backend != {LATEST} or len(versions) > 1:
            raise ValueError(
                f"Wasabi versions {sorted(versions)} cannot run together: only {LATEST!r} has no "
                f"backend, and every wallet and the distributor must then use {LATEST!r}"
            )
        return BackendArchitecture.COORDINATOR_ONLY
    if any(has_coordinator(version) for version in versions):
        return BackendArchitecture.SPLIT
    return BackendArchitecture.LEGACY


def get_backend_version(architecture: BackendArchitecture) -> str:
    return BACKEND_VERSION_MAP[architecture]
