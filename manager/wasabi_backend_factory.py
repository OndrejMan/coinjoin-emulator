"""Factory for creating appropriate Wasabi backend and coordinator instances."""

from manager.wasabi_backend import WasabiBackend
from manager.wasabi_backend_26 import WasabiBackend26
from manager.wasabi_backend_protocol import WasabiBackendProtocol
from manager.wasabi_coordinator import WasabiCoordinator
from manager.wasabi_coordinator_protocol import WasabiCoordinatorProtocol
from manager.wasabi_versions import BackendArchitecture, get_backend_version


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


def get_backend_image_names(architecture: BackendArchitecture) -> list[str]:
    version = get_backend_version(architecture)
    if architecture == BackendArchitecture.SPLIT:
        return [f"wasabi-backend:{version}", f"wasabi-coordinator:{version}"]
    if architecture == BackendArchitecture.COORDINATOR_ONLY:
        return [f"wasabi-coordinator:{version}"]
    return [f"wasabi-backend:{version}"]
