"""Factory for creating appropriate Wasabi backend and coordinator instances."""

from enum import Enum

from manager.wasabi_backend import WasabiBackend
from manager.wasabi_backend_26 import WasabiBackend26
from manager.wasabi_backend_protocol import WasabiBackendProtocol
from manager.wasabi_coordinator import WasabiCoordinator
from manager.wasabi_coordinator_protocol import WasabiCoordinatorProtocol
from manager.wasabi_versions import LATEST, has_backend, version_at_least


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
    """Detect which backend architecture to use based on client versions.
    
    Args:
        versions: Set of Wasabi client versions in use
        
    Returns:
        LEGACY for versions < 2.6.0 (integrated backend+coordinator)
        SPLIT for 2.6.0 (separate backend and coordinator)
        COORDINATOR_ONLY for latest (coordinator only, no backend)

    Raises:
        ValueError: when backend-less clients are mixed with older ones, which
            need a backend and a coordinator of their own version.
    """
    without_backend = {version for version in versions if not has_backend(version)}
    if without_backend:
        if without_backend != {LATEST} or len(versions) > 1:
            raise ValueError(
                f"Wasabi versions {sorted(versions)} cannot run together: only {LATEST!r} has no "
                f"backend, and every wallet and the distributor must then use {LATEST!r}"
            )
        return BackendArchitecture.COORDINATOR_ONLY
    if any(version_at_least(version, "2.6.0") for version in versions):
        return BackendArchitecture.SPLIT
    return BackendArchitecture.LEGACY


def create_backend(
    architecture: BackendArchitecture,
    host: str = "localhost",
    port: int = 37127,
    internal_ip: str = "",
    proxy: str = ""
) -> WasabiBackendProtocol:
    """Create an appropriate backend instance based on architecture.
    
    Args:
        architecture: The backend architecture to use
        host: Backend host address
        port: Backend port
        internal_ip: Internal IP address for container communication
        proxy: Proxy URL if using one
        
    Returns:
        A backend instance implementing WasabiBackendProtocol
    """
    if architecture == BackendArchitecture.COORDINATOR_ONLY:
        raise ValueError("the coordinator-only architecture has no Wasabi backend")
    if architecture == BackendArchitecture.SPLIT:
        return WasabiBackend26(host=host, port=port, internal_ip=internal_ip, proxy=proxy)
    return WasabiBackend(host=host, port=port, internal_ip=internal_ip, proxy=proxy)


def create_coordinator(
    host: str = "localhost",
    port: int = 37128,
    internal_ip: str = "",
    proxy: str = ""
) -> WasabiCoordinatorProtocol:
    """Create a coordinator instance.
    
    Note: Only used with the "split" (2.6.0) and "coordinator-only" (latest) architectures.
    
    Args:
        host: Coordinator host address
        port: Coordinator port
        internal_ip: Internal IP address for container communication
        proxy: Proxy URL if using one
        
    Returns:
        A coordinator instance implementing WasabiCoordinatorProtocol
    """
    return WasabiCoordinator(host=host, port=port, internal_ip=internal_ip, proxy=proxy)


def get_backend_version(architecture: BackendArchitecture) -> str:
    return BACKEND_VERSION_MAP[architecture]


def get_backend_image_names(architecture: BackendArchitecture) -> list[str]:
    version = get_backend_version(architecture)
    if architecture == BackendArchitecture.SPLIT:
        return [f"wasabi-backend:{version}", f"wasabi-coordinator:{version}"]
    if architecture == BackendArchitecture.COORDINATOR_ONLY:
        return [f"wasabi-coordinator:{version}"]
    return [f"wasabi-backend:{version}"]
