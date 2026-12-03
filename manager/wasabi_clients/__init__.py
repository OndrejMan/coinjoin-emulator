from manager.wasabi_clients.wasabi_client_v1 import WasabiClientV1
from manager.wasabi_clients.wasabi_client_v2 import WasabiClientV2
from manager.wasabi_clients.wasabi_client_v26 import WasabiClientV26
from manager.wasabi_clients.wasabi_client_v204 import WasabiClientV204
from manager.wasabi_versions import version_below


def WasabiClient(version):
    if version_below(version, "2.0.0"):
        return WasabiClientV1
    if version_below(version, "2.0.4"):
        return WasabiClientV2
    if version_below(version, "2.6.0"):
        return WasabiClientV204
    return WasabiClientV26
