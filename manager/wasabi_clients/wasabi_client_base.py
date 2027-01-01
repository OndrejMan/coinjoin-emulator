import json
import random
import sys
from collections.abc import Callable
from time import monotonic, sleep, time
from typing import TypedDict

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

from manager.exceptions import RpcError
from manager.wasabi_versions import version_below

WALLET_NAME = "wallet"

RETRY_BACKOFF_SECONDS = 1
ADDRESS_RETRY_DELAYS = (1, 2, 4, 8, 16, 30)
COINJOIN_RETRY_DELAYS = (1, 2, 4, 8)
JSON_RPC_INTERNAL_ERROR = -32603
POSTMIX_SETTLEMENT_TIMEOUT_SECONDS = 300

TRANSIENT_INTERNAL_ERRORS = (
    "Destination array was not long enough",
    "Collection was modified",
    "Sequence contains no elements",
)


class WasabiCoin(TypedDict):
    """The ``listunspentcoins`` fields that mixed-coin selection reads."""
    txid: str
    index: int
    amount: int
    anonymityScore: float
    confirmed: bool


def _is_transient(error) -> bool:
    return (
        isinstance(error, dict)
        and error.get("code") == JSON_RPC_INTERNAL_ERROR
        and any(fragment in str(error.get("message", "")) for fragment in TRANSIENT_INTERNAL_ERRORS)
    )


def _connect_failed(error: Exception) -> bool:
    """Only retry a wallet command when the connection was never established."""
    if isinstance(error, requests.exceptions.ConnectTimeout):
        return True
    if not isinstance(error, requests.exceptions.ConnectionError) or not error.args:
        return False
    # requests wraps urllib3's connection refusal in ConnectionError(MaxRetryError(...)).
    reason = error.args[0]
    if isinstance(reason, MaxRetryError):
        reason = reason.reason
    return isinstance(reason, (NewConnectionError, ConnectionRefusedError))


class WasabiClientBase:
    # HTTP basic credentials of the client's JSON-RPC server; None sends none.
    rpc_auth: tuple[str, str] | None = None

    def __init__(
        self,
        host="localhost",
        port=37128,
        name="wasabi-client",
        proxy="",
        version="2.0.4",
        delay=(0, 0),
        stop=(0, 0),
    ):
        self.host = host
        self.port = port
        self.name = name
        self.proxy = proxy
        self.version = version
        self.delay = delay
        self.stop = stop
        self.send_fee_rate: int | None = None  # sat/vB for this client's send RPC only
        self.terminal_state: Callable[[str], str | None] | None = None
        self.postmix_position: Callable[[], tuple[int, int] | None] | None = None

    def _rpc(self, request, wallet=True, timeout=5, repeat=1, wallet_name=None):
        request["jsonrpc"] = "2.0"
        request["id"] = "1"

        if version_below(self.version, "2.0.4"):
            wallet = False

        last_error = None
        for attempt in range(repeat):
            try:
                response = requests.post(
                    f"http://{self.host}:{self.port}/{(wallet_name or WALLET_NAME) if wallet else ''}",
                    data=json.dumps(request),
                    proxies=dict(http=self.proxy),
                    auth=self.rpc_auth,
                    timeout=timeout,
                )
            # A refused connection is as transient as a timeout: the wallet API can
            # refuse a call while Wasabi stops mixing, before the store loop runs.
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as error:
                last_error = error
                if attempt + 1 < repeat:
                    sleep(RETRY_BACKOFF_SECONDS)
                continue
            if "error" in response.json():
                error = response.json()["error"]
                if _is_transient(error) and attempt + 1 < repeat:
                    sleep(RETRY_BACKOFF_SECONDS)
                    continue
                raise RpcError(error)
            if "result" in response.json():
                return response.json()["result"]
            return None
        if last_error is not None:
            raise last_error
        raise RpcError(f"no answer from {self.host}:{self.port} after {repeat} attempts")

    def get_status(self):
        request = {
            "method": "getstatus",
        }
        return self._rpc(request, wallet=False)

    def _create_wallet(self, wallet_name: str | None = None):
        request = {
            "method": "createwallet",
            "params": [wallet_name or WALLET_NAME, ""],
        }
        return self._rpc(request)

    def get_new_address(self):
        request = {
            "method": "getnewaddress",
            "params": ["label"],
        }
        # A newly started wallet can report Started before its keys are ready.
        # Retry only this address request, never the funding loop or its payments.
        attempts = len(ADDRESS_RETRY_DELAYS) + 1
        attempt = 1
        while True:
            try:
                return self._rpc(request)["address"]
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError, RpcError) as error:
                label = f"{self.name} getnewaddress (attempt {attempt} of {attempts})"
                if attempt == attempts or (
                    isinstance(error, RpcError) and not (error.args and _is_transient(error.args[0]))
                ):
                    print(f"{label} failed: {error}", file=sys.stderr)
                    raise
                delay = ADDRESS_RETRY_DELAYS[attempt - 1]
                print(f"{label} failed: {error}, retrying in {delay}s", file=sys.stderr)
                sleep(delay)
                attempt += 1

    def get_wallet_info(self, timeout=None, wallet_name=None, *, repeat=1):
        request = {
            "method": "getwalletinfo",
        }
        return self._rpc(request, timeout=timeout, wallet_name=wallet_name, repeat=repeat)

    def get_balance(self, timeout=None, wallet_name=None):
        return self.get_wallet_info(timeout=timeout, wallet_name=wallet_name)["balance"]

    def wallet_started(self, timeout=None) -> bool:
        info = self.get_wallet_info(timeout=timeout)
        # 2.6.0 reports "state"; from 2.7 getwalletinfo reports "loaded" instead.
        if "loaded" in info:
            return "balance" in info and info["loaded"] is True
        return "balance" in info and info.get("state", "Started") == "Started"

    def wait_wallet(self, timeout=None):
        start = time()
        while timeout is None or time() - start < timeout:
            try:
                self._create_wallet()
            except Exception:
                pass

            try:
                if self.wallet_started(timeout=5):
                    return True
            except Exception:
                pass

            sleep(0.1)
        return False

    def _list_unspent_coins(self):
        request = {
            "method": "listunspentcoins",
        }
        return self._rpc(request)

    def _fee_params(self) -> dict[str, int]:
        if self.send_fee_rate is not None:
            return {"feeRate": self.send_fee_rate}
        return self._estimated_fee_params()

    def _estimated_fee_params(self) -> dict[str, int]:
        """Ask the wallet to estimate the fee for two blocks."""
        return {"feeTarget": 2}

    def send(self, invoices):
        unspent_coins = self._list_unspent_coins()
        random.shuffle(unspent_coins)

        cost = sum(map(lambda x: x[1], invoices))
        coins = []
        for coin in unspent_coins:
            coins.append({"transactionid": coin["txid"], "index": coin["index"]})
            cost -= coin["amount"]
            if cost < 0:
                break
        else:
            raise Exception("Not enough BTC")

        payments = list(map(lambda x: {"sendto": x[0], "amount": x[1]}, invoices))

        request = {
            "method": "send",
            "params": {
                "payments": payments,
                "coins": coins,
                **self._fee_params(),
                "password": "",
            },
        }
        return self._rpc(request, timeout=None)

    def send_mixed_coins(
        self,
        destination: str,
        value: int | None = None,
        min_anon_score: float | None = None,
        unspent: Callable[[str, int], bool] | None = None,
        coin_selection: str = "anon_score",
    ) -> dict[str, object] | None:
        """Spend mixed coins to ``destination`` in one transaction without change.

        Confirmed coins with an anonymity score of at least ``min_anon_score``
        (default: above 1, i.e. coins that went through a coinjoin) cover ``value``,
        or all of them are taken when ``value`` is None; ``coin_selection`` decides
        which coins cover it, see ``_select_mixed_coins``. The whole selection is
        paid out with the fee subtracted, so no change output re-enters the wallet
        as fresh liquidity. ``unspent`` drops coins the node already sees spent.
        The schedule stops mixing before this call; a 2.6 all-spend waits for
        settlement against the node before selecting its coins. Return None if a
        target-based schedule reached its limit before the send RPC.
        """
        if value is None and unspent is not None:
            self._wait_for_postmix_settlement(unspent)
        selected, total = self._select_mixed_coins(value, min_anon_score, unspent, coin_selection)
        request = {
            "method": "send",
            "params": {
                "payments": [{"sendto": destination, "amount": total, "label": "postmix", "subtractFee": True}],
                "coins": [{"transactionid": coin["txid"], "index": coin["index"]} for coin in selected],
                **self._fee_params(),
                "password": "",
            },
        }
        # Settlement and coin selection can span several blocks or rounds.
        timing = {}
        if self.postmix_position is not None:
            position = self.postmix_position()
            if position is None:
                return None
            timing = {"block": position[0], "round": position[1]}
        result = self._rpc(request, timeout=None)
        return {
            **timing,
            "txid": result.get("txid") if isinstance(result, dict) else None,
            "amount_sats": total,
            "coins": [
                {
                    "txid": coin["txid"],
                    "index": coin["index"],
                    "amount": coin["amount"],
                    "anonymity_score": coin["anonymityScore"],
                }
                for coin in selected
            ],
        }

    def check_mixed_coins(
        self,
        value: int | None = None,
        min_anon_score: float | None = None,
        unspent: Callable[[str, int], bool] | None = None,
    ) -> None:
        """Raise like ``send_mixed_coins`` when the mixed coins cannot cover ``value`` yet."""
        self._select_mixed_coins(value, min_anon_score, unspent)

    def _wait_for_postmix_settlement(self, unspent: Callable[[str, int], bool]) -> None:
        """A 2.6 sweep waits for its last round's confirmed outputs after stopping.

        stopcoinjoin queues a stop during a critical phase. Until the wallet
        processes the confirming block, its old inputs may still look unspent
        and its new outputs are absent. Check every coin, including score-1
        inputs, against the node before declaring the sweep ready.
        """
        if version_below(self.version, "2.6.0"):
            return
        deadline = monotonic() + POSTMIX_SETTLEMENT_TIMEOUT_SECONDS
        reason = "coinjoin has not stopped"
        print(f"- {self.name} waiting for its last coinjoin and wallet confirmations before spending all mixed coins")
        while monotonic() < deadline:
            info = self.get_wallet_info(timeout=5)
            if info.get("coinjoinStatus") != "Idle":
                reason = f"coinjoin status is {info.get('coinjoinStatus', 'unavailable')}"
            else:
                coins = self._list_unspent_coins()
                if any(not coin.get("confirmed") for coin in coins):
                    reason = "wallet still has unconfirmed coins"
                else:
                    for coin in coins:
                        if monotonic() >= deadline:
                            reason = "checking the wallet's coins exceeded the timeout"
                            break
                        if not unspent(coin["txid"], coin["index"]):
                            reason = "wallet still lists inputs already spent by the node"
                            break
                    else:
                        return
            sleep(1)
        raise TimeoutError(
            f"{self.name} could not settle its all-mixed-coins spend within "
            f"{POSTMIX_SETTLEMENT_TIMEOUT_SECONDS} s: {reason}"
        )

    @staticmethod
    def _select_coins_by_anon_score(
        candidates: list[WasabiCoin], value: int
    ) -> tuple[list[WasabiCoin], int]:
        """Take the most private coins until they cover ``value``."""
        selected = []
        total = 0
        for coin in candidates:
            if total >= value:
                break
            selected.append(coin)
            total += coin["amount"]
        return selected, total

    @staticmethod
    def _select_coins_by_amount(candidates: list[WasabiCoin], value: int) -> tuple[list[WasabiCoin], int]:
        """Take coins that keep the amount above ``value`` small."""
        remaining = sorted(candidates, key=lambda coin: coin["amount"])
        selected = []
        total = 0
        while remaining and total < value:
            covering = [coin for coin in remaining if coin["amount"] >= value - total]
            coin = covering[0] if covering else remaining[-1]
            remaining.remove(coin)
            selected.append(coin)
            total += coin["amount"]
        return selected, total

    def _select_mixed_coins(
        self,
        value: int | None = None,
        min_anon_score: float | None = None,
        unspent: Callable[[str, int], bool] | None = None,
        coin_selection: str = "anon_score",
    ) -> tuple[list[WasabiCoin], int]:
        """Confirmed mixed coins covering ``value`` (all of them when None), and their sum.

        ``anon_score`` takes the most private coins first, so one big coin can pay
        out far more than ``value``. ``amount`` keeps the overshoot small: it takes
        the smallest coin that covers what is left, or the largest coin when none does.

        The wallet sees no mempool, so a coinjoin it just signed leaves its inputs
        listed as unspent until a block confirms it; spending them again is a
        low-fee replacement the node rejects. ``unspent`` asks the node instead.
        """
        def is_mixed(coin: WasabiCoin) -> bool:
            score = coin.get("anonymityScore") or 0
            return score > 1 if min_anon_score is None else score >= min_anon_score

        candidates = sorted(
            (
                coin
                for coin in self._list_unspent_coins()
                if coin.get("confirmed")
                and is_mixed(coin)
                and (unspent is None or unspent(coin["txid"], coin["index"]))
            ),
            key=lambda coin: coin["anonymityScore"],
            reverse=True,
        )
        selected: list[WasabiCoin]
        total: int
        if value is None:
            selected = candidates
            total = sum(coin["amount"] for coin in selected)
        elif coin_selection == "amount":
            selected, total = self._select_coins_by_amount(candidates, value)
        elif coin_selection == "anon_score":
            selected, total = self._select_coins_by_anon_score(candidates, value)
        else:
            raise ValueError(f"unsupported coin selection: {coin_selection}")
        if not selected or (value is not None and total < value):
            raise RuntimeError(f"{self.name} has {total} sats of mixed coins, {value or 'any'} sats requested")
        return selected, total

    def _coinjoin_rpc(self, request, timeout):
        # A lost response can mean the command already took effect. Keep the
        # broader retry policy for wallet queries out of this path.
        attempts = len(COINJOIN_RETRY_DELAYS) + 1
        attempt = 1
        while True:
            try:
                return self._rpc(request, timeout=timeout)
            except (requests.exceptions.RequestException, RpcError) as error:
                label = f"{self.name} {request['method']} (attempt {attempt} of {attempts})"
                if not _connect_failed(error) or attempt == attempts:
                    print(f"{label} failed: {error}", file=sys.stderr)
                    raise
                stopped = self.terminal_state(self.name) if self.terminal_state else None
                if stopped:
                    print(f"{label} failed: {error} (container state: {stopped})", file=sys.stderr)
                    raise
                delay = COINJOIN_RETRY_DELAYS[attempt - 1]
                print(f"{label} failed: {error}, retrying in {delay}s", file=sys.stderr)
                sleep(delay)
                attempt += 1

    def start_coinjoin(self):
        request = {
            "method": "startcoinjoin",
            "params": ["", "True", "True"],
        }
        return self._coinjoin_rpc(request, timeout=(5, None))

    def stop_coinjoin(self):
        request = {
            "method": "stopcoinjoin",
        }
        return self._coinjoin_rpc(request, timeout=5)

    def list_coins(self):
        request = {
            "method": "listcoins",
        }
        return self._rpc(request, timeout=10, repeat=3)

    def list_unspent_coins(self):
        request = {
            "method": "listunspentcoins",
        }
        return self._rpc(request, timeout=10, repeat=3)

    def list_keys(self):
        request = {
            "method": "listkeys",
        }
        return self._rpc(request, timeout=10, repeat=3)

    def get_history(self):
        request = {
            "method": "gethistory",
        }
        return self._rpc(request, timeout=10, repeat=3)

    def wait_ready(self, timeout=120):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            try:
                self.get_status()
                return
            except Exception:
                pass
            sleep(0.1)
        raise TimeoutError(f"{self.__class__.__name__} at {self.host}:{self.port} was not ready after {timeout}s")
