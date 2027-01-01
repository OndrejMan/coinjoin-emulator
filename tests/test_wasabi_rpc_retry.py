"""Retry behaviour of the Wasabi client RPC."""

from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest
import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

from manager.engine.wasabi_engine import WasabiEngine
from manager.exceptions import RpcError
from manager.wasabi_clients.wasabi_client_base import WasabiClientBase


def client() -> WasabiClientBase:
    return WasabiClientBase(name="wasabi-client-distributor", host="host", port=37131)


def ok(body):
    result = Mock()
    result.json.return_value = body
    return result


def refused():
    # Same exception chain as the requests adapter for a refused TCP connection.
    reason = NewConnectionError(None, "[Errno 111] Connection refused")
    return requests.exceptions.ConnectionError(MaxRetryError(None, "/wallet", reason))


@pytest.mark.parametrize("command", ["start_coinjoin", "stop_coinjoin"])
def test_coinjoin_command_recovers_from_connect_failures(command, capsys):
    wallet = client()
    wallet.terminal_state = Mock(return_value=None)
    answers = [refused(), requests.exceptions.ConnectTimeout(), ok({"result": "ok"})]
    with (
        patch("requests.post", side_effect=answers) as post,
        patch("manager.wasabi_clients.wasabi_client_base.sleep") as slept,
    ):
        assert getattr(wallet, command)() == "ok"

    assert post.call_count == 3
    assert post.call_args_list[0] == post.call_args_list[1] == post.call_args_list[2]
    assert slept.call_args_list == [call(1), call(2)]
    assert wallet.terminal_state.call_count == 2
    logs = capsys.readouterr().err.splitlines()
    assert len(logs) == 2
    assert f"{wallet.name} {command.replace('_', '')} (attempt 1 of 5)" in logs[0]


@pytest.mark.parametrize("command", ["start_coinjoin", "stop_coinjoin"])
def test_coinjoin_command_stops_after_five_refusals(command, capsys):
    failures = [refused() for _ in range(5)]
    with (
        patch("requests.post", side_effect=failures) as post,
        patch("manager.wasabi_clients.wasabi_client_base.sleep") as slept,
    ):
        with pytest.raises(requests.exceptions.ConnectionError) as raised:
            getattr(client(), command)()

    assert raised.value is failures[-1]
    assert post.call_count == 5
    assert slept.call_args_list == [call(1), call(2), call(4), call(8)]
    assert "attempt 5 of 5" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["start_coinjoin", "stop_coinjoin"])
@pytest.mark.parametrize(
    "answer",
    [
        requests.exceptions.ReadTimeout(),
        requests.exceptions.ConnectionError("response lost"),
        ok({"error": {"code": -32603, "message": "Collection was modified"}}),
    ],
)
def test_coinjoin_command_is_not_replayed_after_possible_delivery(command, answer):
    with (
        patch("requests.post", side_effect=[answer]) as post,
        patch("manager.wasabi_clients.wasabi_client_base.sleep") as slept,
    ):
        with pytest.raises((requests.exceptions.RequestException, RpcError)):
            getattr(client(), command)()

    post.assert_called_once()
    slept.assert_not_called()


def test_a_new_address_survives_one_connect_timeout() -> None:
    """fund_distributor asks 200 times in a row; one blip must not end the run."""
    answers = [
        requests.exceptions.ConnectTimeout("connect timed out"),
        ok({"result": {"address": "bcrt1qexample"}}),
    ]
    with patch("manager.wasabi_clients.wasabi_client_base.requests.post", side_effect=answers), \
         patch("manager.wasabi_clients.wasabi_client_base.sleep") as slept:
        assert client().get_new_address() == "bcrt1qexample"

    slept.assert_called_once()


def test_retries_are_spread_out_but_not_after_the_last_attempt(capsys) -> None:
    timeout = requests.exceptions.ConnectTimeout("connect timed out")
    with patch(
        "manager.wasabi_clients.wasabi_client_base.requests.post",
        side_effect=timeout,
    ) as post, patch("manager.wasabi_clients.wasabi_client_base.sleep") as slept:
        with pytest.raises(requests.exceptions.ConnectTimeout):
            client().get_new_address()

    assert post.call_count == 7
    assert slept.call_args_list == [call(1), call(2), call(4), call(8), call(16), call(30)]
    logs = capsys.readouterr().err.splitlines()
    assert len(logs) == 7
    assert "getnewaddress (attempt 7 of 7) failed" in logs[-1]
    assert "retrying" not in logs[-1]


def test_coins_survive_one_refused_connection() -> None:
    """store_client_logs asks once per wallet; one refusal used to end a finished run."""
    answers = [
        requests.exceptions.ConnectionError("[Errno 111] Connection refused"),
        ok({"result": [{"txid": "a" * 64, "index": 0}]}),
    ]
    with patch("manager.wasabi_clients.wasabi_client_base.requests.post", side_effect=answers), \
         patch("manager.wasabi_clients.wasabi_client_base.sleep") as slept:
        assert client().list_coins() == [{"txid": "a" * 64, "index": 0}]

    slept.assert_called_once()


def test_a_wallet_that_keeps_refusing_still_fails() -> None:
    """Missing coins or keys of one wallet break the ground truth, so the run must fail."""
    refused = requests.exceptions.ConnectionError("[Errno 111] Connection refused")
    with patch(
        "manager.wasabi_clients.wasabi_client_base.requests.post",
        side_effect=[refused, refused, refused],
    ) as post, patch("manager.wasabi_clients.wasabi_client_base.sleep") as slept:
        with pytest.raises(requests.exceptions.ConnectionError):
            client().list_coins()

    assert post.call_count == 3
    assert slept.call_count == 2


def test_an_unknown_wallet_is_not_retried() -> None:
    with patch(
        "manager.wasabi_clients.wasabi_client_base.requests.post",
        return_value=ok({"error": "no such wallet"}),
    ) as post:
        with pytest.raises(RpcError):
            client().get_new_address()

    assert post.call_count == 1


RACE = {
    "code": -32603,
    "message": "Destination array was not long enough. Check the destination index, "
    "length, and the array's lower bounds. (Parameter 'destinationArray')",
}


def test_a_new_address_survives_the_key_cache_race() -> None:
    """Wasabi 2.6.0 races its synchronizer on the key cache; the retry gets the address."""
    with patch(
        "manager.wasabi_clients.wasabi_client_base.requests.post",
        side_effect=[ok({"error": RACE}), ok({"result": {"address": "bcrt1qexample"}})],
    ), patch("manager.wasabi_clients.wasabi_client_base.sleep") as slept:
        assert client().get_new_address() == "bcrt1qexample"

    slept.assert_called_once()


def test_funding_retries_only_the_pending_address_on_an_empty_key_sequence(capsys) -> None:
    engine = WasabiEngine(SimpleNamespace(), driver=None)
    engine.node = Mock()
    engine.distributor = client()
    empty = {"code": -32603, "message": "Sequence contains no elements"}
    answers = [
        ok({"result": {"address": "first"}}),
        *[ok({"error": empty}) for _ in range(6)],
        ok({"result": {"address": "second"}}),
        ok({"result": {"balance": 100_000_000}}),
    ]
    with (
        patch("manager.engine.engine_base.DISTRIBUTOR_UTXOS", 2),
        patch("requests.post", side_effect=answers),
        patch("manager.wasabi_clients.wasabi_client_base.sleep") as slept,
    ):
        engine.fund_distributor(1)

    assert engine.node.fund_address.call_args_list == [call("first", 0.5), call("second", 0.5)]
    delays = [1, 2, 4, 8, 16, 30]
    assert slept.call_args_list == [call(delay) for delay in delays]
    logs = capsys.readouterr().err.splitlines()
    assert len(logs) == len(delays)
    for attempt, (line, delay) in enumerate(zip(logs, delays, strict=True), start=1):
        assert f"wasabi-client-distributor getnewaddress (attempt {attempt} of 7)" in line
        assert "Sequence contains no elements" in line
        assert f"retrying in {delay}s" in line


def test_a_persisting_key_cache_race_still_fails() -> None:
    with patch(
        "manager.wasabi_clients.wasabi_client_base.requests.post",
        return_value=ok({"error": RACE}),
    ) as post, patch("manager.wasabi_clients.wasabi_client_base.sleep"):
        with pytest.raises(RpcError):
            client().get_new_address()

    assert post.call_count == 7


def test_other_internal_errors_are_not_retried() -> None:
    """-32603 also carries deterministic failures such as an unloaded wallet."""
    with patch(
        "manager.wasabi_clients.wasabi_client_base.requests.post",
        return_value=ok({"error": {"code": -32603, "message": "There is no wallet loaded."}}),
    ) as post, patch("manager.wasabi_clients.wasabi_client_base.sleep") as slept:
        with pytest.raises(RpcError):
            client().get_new_address()

    assert post.call_count == 1
    slept.assert_not_called()
