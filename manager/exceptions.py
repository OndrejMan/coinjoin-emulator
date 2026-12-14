class CoinjoinEmulatorError(RuntimeError):
    """Base exception for expected emulator runtime failures."""


class RpcError(CoinjoinEmulatorError):
    """Raised when an emulator RPC endpoint returns an error response."""


class StartupError(CoinjoinEmulatorError):
    """Raised when emulator infrastructure cannot be started."""


class PodReservationError(StartupError):
    """Restarting a client by name cannot recover a failed reservation check."""


class KubernetesResourceQuotaError(CoinjoinEmulatorError):
    """Raised when Kubernetes rejects an emulator resource due to a hard quota."""


class StartupQuotaError(KubernetesResourceQuotaError):
    """Explicit quota denial before simulation, eligible for a fresh admission check."""
