"""The ``latest`` Wasabi client: JSON-RPC authentication, wallet loading and fees."""

from unittest.mock import Mock, patch

import pytest

from manager.wasabi_clients import WasabiClient
from manager.wasabi_clients.wasabi_client_latest import WasabiClientLatest
from manager.wasabi_clients.wasabi_client_v26 import WasabiClientV26


def test_latest_client_authenticates_to_the_json_rpc_server() -> None:
    assert WasabiClient("latest") is WasabiClientLatest
    assert WasabiClient("2.6.0") is WasabiClientV26
    assert WasabiClientV26.rpc_auth is None

    with patch("manager.wasabi_clients.wasabi_client_base.requests.post") as post:
        post.return_value.json.return_value = {"result": {"state": "Ready"}}
        WasabiClientLatest(host="client").get_status()

    assert post.call_args.kwargs["auth"] == ("emulator", "emulator")


@pytest.mark.parametrize(
    ("info", "started"),
    [
        ({"balance": 0, "loaded": True}, True),
        ({"balance": 0, "loaded": False}, False),
        ({"balance": 0, "state": "Started"}, True),
        ({"balance": 0, "state": "Starting"}, False),
    ],
)
def test_wallet_started_reads_loaded_or_state(info: dict[str, object], started: bool) -> None:
    client = WasabiClientV26(version="latest")
    client.get_wallet_info = Mock(return_value=info)  # type: ignore[method-assign]

    assert client.wallet_started() is started


def test_latest_client_loads_the_wallet_it_created() -> None:
    client = WasabiClientLatest(host="client")
    calls: list[str] = []

    def rpc(request: dict[str, object], **_kwargs: object) -> object:
        calls.append(str(request["method"]))
        return {"balance": 0, "loaded": True} if request["method"] == "getwalletinfo" else None

    client._rpc = rpc  # type: ignore[method-assign]  # pylint: disable=protected-access

    assert client.wait_wallet(timeout=5)
    assert calls == ["createwallet", "loadwallet", "getwalletinfo"]


def test_latest_client_pays_its_two_block_estimate_as_a_fee_rate() -> None:
    client = WasabiClientLatest(host="client")
    requests: list[dict[str, object]] = []

    def rpc(request: dict[str, object], **_kwargs: object) -> object:
        requests.append(request)
        if request["method"] == "getfeerates":
            return {"2": 144.714, "6": 144.142}
        if request["method"] == "listunspentcoins":
            return [{"txid": "a" * 64, "index": 0, "amount": 5000, "anonymityScore": 1, "confirmed": True}]
        return {"txid": "b" * 64}

    client._rpc = rpc  # type: ignore[method-assign]  # pylint: disable=protected-access
    client.send([("bcrt1qdestination", 1000)])

    params = requests[-1]["params"]
    assert isinstance(params, dict)
    assert params["feeRate"] == 145
    assert "feeTarget" not in params
