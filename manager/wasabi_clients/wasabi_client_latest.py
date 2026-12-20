import math
from time import sleep, time

from manager.exceptions import RpcError

from .wasabi_client_base import WALLET_NAME
from .wasabi_client_v26 import WasabiClientV26

# Since 2.7 the daemon's JSON-RPC server requires HTTP basic authentication: empty
# credentials no longer allow anonymous access. The regtest client container sets
# these in containers/wasabi-clients/latest/run.sh.
LATEST_RPC_USER = "emulator"
LATEST_RPC_PASSWORD = "emulator"


class WasabiClientLatest(WasabiClientV26):
    rpc_auth = (LATEST_RPC_USER, LATEST_RPC_PASSWORD)

    def __init__(
        self,
        host: str = "localhost",
        port: int = 37128,
        name: str = "wasabi-client",
        proxy: str = "",
        version: str = "latest",
        delay: tuple[int, int] = (0, 0),
        stop: tuple[int, int] = (0, 0),
    ) -> None:
        super().__init__(host, port, name, proxy, version, delay, stop)

    def _estimated_fee_params(self) -> dict[str, int]:
        """Pay the client's own two-block estimate as an explicit fee rate.

        Since 2.7 a wallet learns fee estimates only from the update that follows its
        loading, which comes at most every 15 minutes and only when the estimate
        changes, so ``feeTarget`` fails with "Cannot get fee estimations." The client
        itself has the estimate from its start; ``send`` takes whole sat/vB.
        """
        estimates = self._rpc({"method": "getfeerates"}, wallet=False)
        if not isinstance(estimates, dict) or "2" not in estimates:
            raise RpcError(f"{self.name} has no two-block fee estimate yet: {estimates!r}")
        return {"feeRate": math.ceil(float(estimates["2"]))}

    def _load_wallet(self, wallet_name: str | None = None) -> None:
        request = {
            "method": "loadwallet",
            "params": [wallet_name or WALLET_NAME],
        }
        self._rpc(request, wallet=False)

    def wait_wallet(self, timeout: float | None = None) -> bool:
        """Create the wallet and start it.

        Since 2.7 naming the wallet in the URL only selects it; ``loadwallet`` starts it.
        """
        start = time()
        while timeout is None or time() - start < timeout:
            for step in (self._create_wallet, self._load_wallet):
                try:
                    step()
                except Exception:  # pylint: disable=broad-exception-caught
                    pass

            try:
                if self.wallet_started(timeout=5):
                    return True
            except Exception:  # pylint: disable=broad-exception-caught
                pass

            sleep(1)
        return False
