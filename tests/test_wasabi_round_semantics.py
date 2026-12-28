"""Wasabi round accounting for the split backend architecture."""

from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest

from manager.engine.configuration import ScenarioConfig, WalletConfig, WasabiConfig
from manager.engine.wasabi_engine import WasabiEngine, successful_broadcast_txids
from manager.wasabi_backend_factory import BackendArchitecture


def split_engine() -> WasabiEngine:
    engine = object.__new__(WasabiEngine)
    engine.backend_architecture = BackendArchitecture.SPLIT
    engine.driver = Mock()
    engine.driver.follow_file = None
    return engine


def test_successful_broadcast_txids_are_deduplicated_across_logs() -> None:
    txid_a, txid_b = "a" * 64, "B" * 64

    assert successful_broadcast_txids(
        [
            f"Successfully broadcasted coinjoin transaction: {txid_a}",
            "\n".join(
                [
                    f"Successfully broadcasted coinjoin transaction: {txid_a}",
                    f"Successfully broadcast coinjoin: {txid_b}",
                ]
            ),
        ]
    ) == {txid_a, txid_b.lower()}


def test_only_successfully_broadcast_transactions_count_as_rounds() -> None:
    engine = split_engine()
    txid_a, txid_b = "a" * 64, "b" * 64
    engine.driver.peek.return_value = "\n".join(
        [
            f"Successfully broadcasted coinjoin transaction: {txid_a}",
            f"Successfully broadcasted coinjoin transaction: {txid_a}",
            f"Successfully broadcasted coinjoin transaction: {txid_b}",
        ]
    )

    assert engine._get_current_round() == 2  # pylint: disable=protected-access


def test_the_run_stops_clients_before_settlement_after_the_round_limit() -> None:
    engine = split_engine()
    client = SimpleNamespace(stop=(0, 0), delay=(0, 0))
    lifecycle = Mock()
    engine.clients = [client]
    engine.start_coinjoin = lifecycle.start
    engine.stop_coinjoin = lifecycle.stop
    engine.node = Mock()
    engine.node.get_block_count.return_value = 100
    engine.node.mine_block = lifecycle.mine
    engine.scenario = ScenarioConfig("test", 1, 0, "test", [WalletConfig(funds=[1])])
    engine.current_round = 0
    engine.current_block = 0
    engine._get_current_round = Mock(return_value=1)  # pylint: disable=protected-access
    engine.update_invoice_payments = Mock()
    engine.update_postmix_spends = Mock()

    with patch("manager.engine.wasabi_engine.sleep"):
        engine.run_engine()

    engine._get_current_round.assert_called_once_with()  # pylint: disable=protected-access
    assert lifecycle.method_calls == [call.stop(client), call.mine(3)]


def client_env(
    version: str, wasabi: WasabiConfig | None, *, default_target: int | None = None, reported: int | None = None
) -> dict[str, str]:
    engine = split_engine()
    if version == "latest":
        engine.backend_architecture = BackendArchitecture.COORDINATOR_ONLY
    engine.args = SimpleNamespace(
        image_prefix="",
        btc_node_ip="",
        wasabi_backend_ip="",
        proxy="",
        in_cluster=False,
        control_ip="localhost",
    )
    engine.node = SimpleNamespace(internal_ip="btc-node")
    engine.backend = SimpleNamespace(internal_ip="wasabi-backend")
    engine.coordinator = SimpleNamespace(internal_ip="wasabi-coordinator")
    engine.scenario = ScenarioConfig("test", 10, 0, version, [], default_anon_score_target=default_target)
    engine.driver.run.return_value = ("client-ip", {37128: 37132}, None)
    client = Mock(name="wasabi-client-000")
    client.wait_wallet.return_value = True
    client.get_wallet_info.return_value = {} if reported is None else {"anonScoreTarget": reported}
    engine.init_wasabi_client = Mock(return_value=client)  # type: ignore[method-assign]

    with patch("manager.engine.wasabi_engine.sleep"):
        engine.start_client(0, WalletConfig(funds=[1], wasabi=wasabi))

    return engine.driver.run.call_args.kwargs["env"]


@pytest.mark.parametrize("version", ["2.6.0", "latest"])
@pytest.mark.parametrize("target", [2, 5, 10, 35, 100, 301, 1_000_000, 2**31 - 1])
def test_configured_target_is_passed_and_verified(version, target, capsys):
    env = client_env(version, WasabiConfig(anon_score_target=target), reported=target)
    assert env["WASABI_ANON_SCORE_TARGET"] == str(target)
    assert "WASABI_REDCOIN_ISOLATION" not in env
    assert f"verified anonScoreTarget={target}" in capsys.readouterr().out


@pytest.mark.parametrize("version", ["2.6.0", "latest"])
@pytest.mark.parametrize("reported", [None, 10])
def test_wrong_or_missing_target_stops_startup(version, reported):
    with pytest.raises(RuntimeError, match="requested anonScoreTarget=35"):
        client_env(version, WasabiConfig(anon_score_target=35), reported=reported)


@pytest.mark.parametrize("version", ["2.6.0", "latest"])
def test_target_defaults_even_with_wallet_settings(version, capsys) -> None:
    env = client_env(version, WasabiConfig(redcoin_isolation=False), default_target=7, reported=7)
    assert env["WASABI_ANON_SCORE_TARGET"] == "7"
    assert "WASABI_REDCOIN_ISOLATION" not in env
    assert "verified anonScoreTarget=7" in capsys.readouterr().out


@pytest.mark.parametrize("version", ["2.6.0", "latest"])
def test_without_target_keeps_the_native_profile(version, capsys) -> None:
    env = client_env(version, WasabiConfig(redcoin_isolation=False))
    assert "WASABI_ANON_SCORE_TARGET" not in env
    assert "WASABI_REDCOIN_ISOLATION" not in env
    assert "redcoin isolation setting ignored" in capsys.readouterr().out


@pytest.mark.parametrize("version", ["2.0.3", "2.0.4", "2.0.4.1", "2.0.5"])
def test_legacy_targets_preserve_wallet_overrides_without_rpc_verification(version: str) -> None:
    inherited = client_env(version, None, default_target=5)
    assert inherited["WASABI_ANON_SCORE_TARGET"] == "5"

    isolation = client_env(version, WasabiConfig(redcoin_isolation=False), default_target=5)
    assert "WASABI_ANON_SCORE_TARGET" not in isolation
    assert isolation["WASABI_REDCOIN_ISOLATION"] == "False"

    explicit = client_env(version, WasabiConfig(anon_score_target="007"), default_target=5)
    assert explicit["WASABI_ANON_SCORE_TARGET"] == "007"


def test_disabled_redcoin_isolation_reaches_the_patched_client() -> None:
    env = client_env("2.0.5", WasabiConfig(anon_score_target=50, redcoin_isolation=False))

    assert env["WASABI_ANON_SCORE_TARGET"] == "50"
    assert env["WASABI_REDCOIN_ISOLATION"] == "False"
