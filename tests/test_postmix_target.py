"""A threshold on individual spend inputs does not establish wallet-wide readiness."""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests

from manager.engine.configuration import ScenarioConfig
from manager.engine.postmix_spends import PostmixTarget
from manager.engine.wasabi_engine import WasabiEngine
from manager.wasabi_clients.wasabi_client_base import WasabiClientBase


def scenario(tmp_path: Path, **changes) -> ScenarioConfig:
    wallet = {
        "funds": [10000],
        "delay_rounds": 7,
        "wasabi": {
            "anon_score_target": 10,
            "postmix_max_wait_rounds": 60,
            "postmix_spends": [
                {"delay_rounds": 3, "value": 5000, "min_anon_score": 10},
                {"delay_rounds": 6, "all": True, "min_anon_score": 10},
            ],
        },
        **changes,
    }
    data = {"name": "target", "rounds": 80, "blocks": 0, "default_version": "2.6.0", "wallets": [wallet]}
    path = tmp_path / "input.json"
    path.write_text(json.dumps(data))
    return ScenarioConfig.from_json_config(path)


@pytest.mark.parametrize("changes", [
    {"version": "2.0.5"},
    {"stop_rounds": 20},
    {"funds": [{"value": 10000, "delay_rounds": 1}]},
    {"wasabi": {"postmix_max_wait_rounds": "yes"}},
    {"wasabi": {"postmix_max_wait_rounds": 60, "anon_score_target": 10}},
    {"wasabi": {"postmix_max_wait_rounds": 60, "postmix_spends": [{"all": True}]}},
])
def test_invalid_target_schedule(tmp_path, changes):
    with pytest.raises(ValueError, match="postmix_max_wait_rounds"):
        scenario(tmp_path, **changes)


@pytest.mark.parametrize("first, second, field", [
    ({"delay_rounds": 6}, {"delay_rounds": 3}, "delay_rounds"),
    ({"delay_blocks": 4}, {"delay_blocks": 3, "delay_rounds": 1}, "delay_blocks"),
    ({"delay_rounds": 1}, {"delay_blocks": 2}, "delay_rounds"),
    ({"delay_blocks": 1}, {"delay_blocks": None}, "delay_blocks"),
])
def test_target_schedule_rejects_decreasing_delays(tmp_path, first, second, field):
    with pytest.raises(ValueError, match=rf"wallets\[0\]\.wasabi\.postmix_spends\[1\]\.{field}"):
        scenario(tmp_path, wasabi={
            "anon_score_target": 10,
            "postmix_max_wait_rounds": 60,
            "postmix_spends": [{"all": True, **first}, {"value": 5000, **second}],
        })


def setup_wallet(tmp_path):
    engine = object.__new__(WasabiEngine)
    engine.current_block = 100
    engine.current_round = 30
    engine._initial_block = 0
    engine._get_current_round = lambda: engine.current_round
    engine.scenario = scenario(tmp_path)
    assert engine.scenario.to_dict()["wallets"][0]["wasabi"]["postmix_max_wait_rounds"] == 60
    engine.node = Mock()
    engine.node.get_block_count = lambda: engine.current_block
    engine.node.get_new_address.return_value = "outside"
    engine.node.is_unspent.return_value = True
    client = WasabiClientBase(version="2.6.0")
    client.start_coinjoin = Mock()
    client.stop_coinjoin = Mock()
    client.get_wallet_info = Mock(return_value={"balance": 10000, "anonScoreTarget": 10, "coinjoinStatus": "Idle"})
    client.list_unspent_coins = Mock(return_value=[
        {"txid": "a", "index": 0, "amount": 6000, "confirmed": True, "anonymityScore": 12},
        {"txid": "b", "index": 1, "amount": 4000, "confirmed": True, "anonymityScore": 10},
    ])
    client._list_unspent_coins = client.list_unspent_coins
    client._rpc = Mock(return_value={"txid": "out"})
    engine.clients = [client]
    engine.prepare_wallet_schedules(engine.scenario.wallets)
    return engine, client


@pytest.mark.parametrize("reason", ["empty", "low", "unconfirmed", "spent", "missing", "partial"])
def test_no_payment_or_stop_when_any_coin_is_not_ready(tmp_path, reason):
    engine, client = setup_wallet(tmp_path)
    coins = client.list_unspent_coins.return_value
    if reason == "low":
        coins[1]["anonymityScore"] = 9.99
    elif reason == "unconfirmed":
        coins[1]["confirmed"] = False
    elif reason == "spent":
        engine.node.is_unspent.side_effect = lambda tx, _: tx != "b"
    elif reason == "missing":
        del coins[1]["anonymityScore"]
    elif reason == "partial":
        coins.pop()
    else:
        coins.clear()
    engine.update_postmix_spends()
    with patch("manager.engine.wasabi_engine.sleep"):
        engine.update_coinjoins()
    if reason == 'missing':
        client.stop_coinjoin.assert_called_once()
    else:
        client.start_coinjoin.assert_called_once()
        client.stop_coinjoin.assert_not_called()
    client._rpc.assert_not_called()
    engine.postmix_spends.store(tmp_path)
    record = json.loads((tmp_path / "postmix_spends.json").read_text())
    assert record["targets"]["0"]["status"] == ("error" if reason == "missing" else "waiting")
    assert all(s["attempts"] == 0 for s in record["spends"])


def test_delays_start_after_idle_recheck_and_wallet_stays_stopped(tmp_path):
    engine, client = setup_wallet(tmp_path)
    engine.update_postmix_spends()
    with patch("manager.engine.wasabi_engine.sleep"):
        engine.update_coinjoins()
    client.stop_coinjoin.assert_called_once()
    client.start_coinjoin.assert_not_called()
    client.get_wallet_info.return_value["coinjoinStatus"] = "In critical phase"
    engine.current_round = 31
    engine.update_postmix_spends()
    assert engine.postmix_spends.targets[0].status == "settling"
    client.get_wallet_info.return_value["coinjoinStatus"] = "Idle"
    engine.current_round = 32
    engine.update_postmix_spends()
    engine.current_round = 34
    engine.update_postmix_spends()
    client._rpc.assert_not_called()
    engine.current_round = 35
    engine.update_postmix_spends()
    assert client._rpc.call_count == 1
    client.list_unspent_coins.return_value = client.list_unspent_coins.return_value[1:]
    client.get_wallet_info.return_value["balance"] = 4000
    engine.current_round = 38
    engine.update_postmix_spends()
    with patch("manager.engine.wasabi_engine.sleep"):
        engine.update_coinjoins()
    client.start_coinjoin.assert_not_called()
    assert client._rpc.call_count == 2
    engine.postmix_spends.store(tmp_path)
    record = json.loads((tmp_path / "postmix_spends.json").read_text())
    target = record["targets"]["0"]
    assert target["round"] == 32 and target["status"] == "ready" and target["score"] == 10
    assert len(target["coins"]) == 2
    assert [s["round"] for s in record["spends"]] == [35, 38]
    assert [s["amount_sats"] for s in record["spends"]] == [6000, 4000]


def test_last_round_can_change_the_wallet_and_delay_the_clock(tmp_path):
    engine, client = setup_wallet(tmp_path)
    engine.update_postmix_spends()
    client.list_unspent_coins.return_value[1]["anonymityScore"] = 2
    engine.update_postmix_spends()
    assert engine.postmix_spends.targets[0].status == "waiting"
    client._rpc.assert_not_called()


def test_target_too_late_for_complete_schedule(tmp_path):
    engine, client = setup_wallet(tmp_path)
    engine.current_round = 67
    engine.scenario.rounds = 73
    engine.update_postmix_spends()
    engine.update_postmix_spends()
    engine.current_round = 80
    engine.update_postmix_spends()
    assert engine.postmix_spends.targets[0].status == "too_late"
    client._rpc.assert_not_called()


@pytest.mark.parametrize("block_limit, expected", [(105, "too_late"), (106, "ready")])
def test_withdrawals_must_fit_before_block_limit_for_this_wallet(tmp_path, block_limit, expected):
    engine, _ = setup_wallet(tmp_path)
    engine.scenario.blocks = block_limit
    engine.postmix_spends.spends[-1].delay_blocks = 5
    engine.update_postmix_spends()
    engine.update_postmix_spends()
    assert engine.postmix_spends.targets[0].status == expected


@pytest.mark.parametrize("wait", [0, -1, 0.1, 1.5, True, "60"])
def test_invalid_wait(tmp_path, wait):
    with pytest.raises(ValueError, match="postmix_max_wait_rounds"):
        scenario(tmp_path, wasabi={"postmix_max_wait_rounds": wait, "anon_score_target": 10,
                                   "postmix_spends": [{"all": True}]})


@pytest.mark.parametrize("percent", [0, -1, 100.01, True, "99", float("nan"), float("inf")])
def test_invalid_percent(tmp_path, percent):
    with pytest.raises(ValueError, match="postmix_target_percent"):
        scenario(tmp_path, wasabi={"postmix_target_percent": percent})


@pytest.mark.parametrize("fields", [{}, {"postmix_max_wait_rounds": None}, {"postmix_target_percent": 99}])
def test_absent_wait_keeps_absolute_timing(tmp_path, fields):
    engine, client = setup_wallet(tmp_path)
    engine.scenario = scenario(tmp_path, wasabi={**fields, "postmix_spends": [
        {"all": True, "delay_rounds": 36}, {"value": 5000, "delay_rounds": 8},
    ]})
    engine.prepare_wallet_schedules(engine.scenario.wallets)
    engine.update_postmix_spends()
    assert not engine.postmix_spends.targets
    assert client._rpc.call_count == 1


def test_timeout_at_planned_start_plus_budget_keeps_other_wallet_mixing(tmp_path):
    engine, client = setup_wallet(tmp_path)
    other = WasabiClientBase(version="2.6.0")
    other.start_coinjoin = Mock()
    other.stop_coinjoin = Mock()
    engine.clients.append(other)
    client.list_unspent_coins.return_value[1]["anonymityScore"] = 4
    with patch("manager.engine.wasabi_engine.sleep"):
        for r in (66, 67, 68):
            engine.current_round = r
            engine.update_postmix_spends()
            engine.update_coinjoins()
    assert client.start_coinjoin.call_count == 1 and client.stop_coinjoin.call_count == 2
    assert other.start_coinjoin.call_count == 3 and not other.stop_coinjoin.called
    client._rpc.assert_not_called()
    engine.postmix_spends.store(tmp_path)
    record = json.loads((tmp_path / "postmix_spends.json").read_text())
    target = record["targets"]["0"]
    assert target["status"] == "timeout" and target["stop_requested_round"] == 67
    assert target["round"] == 68  # First settled check after requesting the stop.
    assert target["eligible_sats"] == 6000 and target["total_sats"] == 10000
    assert target["achieved_percent"] == 60 and target["target_percent"] == 100
    assert [(c["amount"], c["anonymityScore"]) for c in target["coins"]] == [(6000, 12), (4000, 4)]
    assert all(not spend["attempts"] for spend in record["spends"])


def test_can_qualify_at_deadline_then_settle(tmp_path):
    engine, _ = setup_wallet(tmp_path)
    engine.current_round = 67
    engine.update_postmix_spends()
    engine.current_round = 68
    engine.update_postmix_spends()
    t = engine.postmix_spends.targets[0]
    assert (t.status, t.first_eligible_round, t.round) == ("ready", 67, 68)


def test_last_possible_e25_start_and_end_of_observation(tmp_path):
    engine, client = setup_wallet(tmp_path)
    engine.postmix_spends.spends[-1].delay_rounds = 12
    engine.current_round = 67
    engine.update_postmix_spends()
    engine.update_postmix_spends()
    assert engine.postmix_spends.targets[0].status == "ready"
    engine.current_round = 80
    engine.update_postmix_spends()
    client._rpc.assert_not_called()


def test_first_observation_past_deadline_cannot_authorize_spending(tmp_path):
    engine, client = setup_wallet(tmp_path)
    engine.current_round = 68
    engine.update_postmix_spends()
    assert engine.postmix_spends.targets[0].status == "settling"
    engine.update_postmix_spends()
    assert engine.postmix_spends.targets[0].status == "timeout"
    client._rpc.assert_not_called()


@pytest.mark.parametrize("reason", ["unconfirmed", "mempool", "balance", "critical", "empty"])
def test_deadline_waits_for_the_last_round_without_restarting(tmp_path, reason):
    engine, client = setup_wallet(tmp_path)
    target = engine.postmix_spends.targets[0]
    coins = client.list_unspent_coins.return_value
    info = client.get_wallet_info.return_value
    if reason == "unconfirmed":
        coins[1]["confirmed"] = False
    elif reason == "mempool":
        engine.node.is_unspent.return_value = False
    elif reason == "balance":
        info["balance"] = 6000
    elif reason == "critical":
        info["coinjoinStatus"] = "In critical phase"
    else:
        client.list_unspent_coins.return_value = []
        info["balance"] = 0

    engine.current_round = 67
    with patch("manager.engine.wasabi_engine.sleep"):
        for _ in range(2):
            engine.update_postmix_spends()
            engine.update_coinjoins()
            assert target.status == "settling" and target.stop_requested_round == 67
            assert target.achieved_percent is None and not target.coins
    client.start_coinjoin.assert_not_called()
    client.stop_coinjoin.assert_called()
    client._rpc.assert_not_called()

    engine.current_block += 1
    coins[1]["confirmed"] = True
    client.list_unspent_coins.return_value = coins
    engine.node.is_unspent.return_value = True
    info.update(balance=10000, coinjoinStatus="Idle")
    engine.update_postmix_spends()
    assert (target.status, target.round, target.block, target.achieved_percent) == ("ready", 67, 101, 100)
    engine.current_round = 70
    engine.update_postmix_spends()
    assert engine.postmix_spends.spends[0].sent["round"] == 70


def test_timeout_records_only_the_replacement_outputs_after_confirmation(tmp_path):
    engine, client = setup_wallet(tmp_path)
    engine.current_round = 67
    coins = client.list_unspent_coins.return_value
    coins[1]["anonymityScore"] = 1
    engine.node.is_unspent.side_effect = lambda txid, _: txid != "b"
    engine.update_postmix_spends()
    engine.update_postmix_spends()
    assert engine.postmix_spends.targets[0].status == "settling"
    coins[1] = dict(coins[1], txid="new", amount=3900, anonymityScore=5, confirmed=False)
    client.get_wallet_info.return_value["balance"] = 9900
    engine.update_postmix_spends()
    assert engine.postmix_spends.targets[0].status == "settling"

    coins[1]["confirmed"] = True
    engine.current_block += 1
    engine.update_postmix_spends()
    engine.postmix_spends.store(tmp_path)
    record = json.loads((tmp_path / "postmix_spends.json").read_text())["targets"]["0"]
    assert (record["status"], record["round"], record["block"]) == ("timeout", 67, 101)
    assert [c["txid"] for c in record["coins"]] == ["a", "new"]
    assert record["total_sats"] == 9900 and record["eligible_sats"] == 6000
    assert record["achieved_percent"] == pytest.approx(100 * 6000 / 9900)
    client._rpc.assert_not_called()


def test_late_confirmation_uses_the_settled_round_for_the_e25_schedule(tmp_path):
    engine, client = setup_wallet(tmp_path)
    engine.postmix_spends.spends[-1].delay_rounds = 12
    engine.current_round = 67
    client.list_unspent_coins.return_value[1]["confirmed"] = False
    engine.update_postmix_spends()
    engine.current_round = 68
    client.list_unspent_coins.return_value[1]["confirmed"] = True
    engine.update_postmix_spends()
    target = engine.postmix_spends.targets[0]
    assert (target.status, target.stop_requested_round, target.round) == ("too_late", 67, 68)
    engine.current_round = 79
    engine.update_postmix_spends()
    client._rpc.assert_not_called()


def test_bad_settlement_data_cannot_relabel_an_old_balance(tmp_path):
    engine, client = setup_wallet(tmp_path)
    coins = client.list_unspent_coins.return_value
    engine.current_round = 66
    coins[1]["anonymityScore"] = 1
    engine.update_postmix_spends()
    engine.current_round = 67
    engine.update_postmix_spends()
    del coins[1]["anonymityScore"]
    engine.update_postmix_spends()
    target = engine.postmix_spends.targets[0]
    assert target.status == "error" and target.error
    assert target.round is None and target.block is None
    assert not target.coins and target.achieved_percent is None
    client._rpc.assert_not_called()


def test_settlement_can_lose_target_at_deadline(tmp_path):
    engine, client = setup_wallet(tmp_path)
    engine.current_round = 66
    engine.update_postmix_spends()
    engine.current_round = 67
    client.list_unspent_coins.return_value[1]["anonymityScore"] = 3
    engine.update_postmix_spends()
    assert engine.postmix_spends.targets[0].status == "timeout"
    client._rpc.assert_not_called()


def test_run_horizon_has_priority_and_rpc_errors_are_not_timeouts(tmp_path):
    engine, client = setup_wallet(tmp_path)
    engine.current_round = engine.scenario.rounds = 55
    engine.update_postmix_spends()
    assert engine.postmix_spends.targets[0].status == "horizon"
    engine.prepare_wallet_schedules(engine.scenario.wallets)
    engine.current_round = 53
    client.list_unspent_coins.side_effect = RuntimeError("RPC unavailable")
    engine.update_postmix_spends()
    t = engine.postmix_spends.targets[0]
    assert t.status == "error" and t.error == "RPC unavailable"
    client._rpc.assert_not_called()


@pytest.mark.parametrize("threshold,expected", [(1, 10000), (10, 9900)])
def test_spend_filter_is_independent_of_value_threshold(tmp_path, threshold, expected):
    engine, client = setup_wallet(tmp_path)
    engine.scenario = scenario(tmp_path, wasabi={
        "postmix_max_wait_rounds": 60, "postmix_target_percent": 99, "anon_score_target": 10,
        "postmix_spends": [{"all": True, "min_anon_score": threshold}],
    })
    engine.prepare_wallet_schedules(engine.scenario.wallets)
    coins = client.list_unspent_coins.return_value
    coins[0]["amount"], coins[1]["amount"], coins[1]["anonymityScore"] = 9900, 100, 1
    engine.update_postmix_spends()
    engine.update_postmix_spends()
    assert engine.postmix_spends.spends[0].sent["amount_sats"] == expected


def test_fractional_threshold_uses_exact_satoshis(tmp_path):
    _, client = setup_wallet(tmp_path)
    coins = client.list_unspent_coins.return_value
    coins[0]["amount"], coins[1]["amount"], coins[1]["anonymityScore"] = 99124999, 875001, 1
    target = PostmixTarget(10, 7, 60, 99.125)
    assert not target.measure(coins, 100, 20)
    coins[0]["amount"], coins[1]["amount"] = 99125000, 875000
    assert target.measure(coins, 101, 21)
    coins[0]["amount"], coins[1]["amount"] = 99999999, 1
    assert not PostmixTarget(10, 7, 60).measure(coins, 102, 22)


@pytest.mark.parametrize("pending", ["waiting", "settling"])
def test_round_stall_closes_unfinished_targets_without_paying(tmp_path, pending):
    engine, client = setup_wallet(tmp_path)
    if pending == "waiting":
        client.list_unspent_coins.return_value[0]["anonymityScore"] = 1
    engine._get_current_round = Mock(return_value=30)
    engine.node.get_block_count = Mock(return_value=100)
    engine.update_invoice_payments = Mock()
    engine.update_coinjoins = Mock()
    with (
        patch("manager.engine.wasabi_engine.time", side_effect=[0, 1, engine.round_stall_timeout]),
        patch("manager.engine.wasabi_engine.sleep"),
    ):
        engine.run_engine()
    engine.store_engine_data(tmp_path)
    target = json.loads((tmp_path / "postmix_spends.json").read_text())["targets"]["0"]
    assert target["status"] == "horizon"
    assert target["stop_requested_round"] == (30 if pending == "settling" else None)
    client._rpc.assert_not_called()


def test_no_overtaking_failed_installment(tmp_path):
    engine, client = setup_wallet(tmp_path)
    engine.update_postmix_spends()
    engine.update_postmix_spends()
    client._rpc.side_effect = RuntimeError("not paid")
    engine.current_round = 36
    engine.update_postmix_spends()
    assert [s.status for s in engine.postmix_spends.spends] == ["failed", "not_due"]
    assert client._rpc.call_count == 1


@pytest.mark.parametrize("limit", ["round", "block", "neither"])
def test_second_due_payment_uses_the_position_after_the_first_send(tmp_path, limit):
    engine, client = setup_wallet(tmp_path)
    engine.scenario.rounds = 10 if limit == "round" else 11
    engine.scenario.blocks = 5 if limit == "block" else 6
    engine.scenario.wallets[0].delay_rounds = 0
    engine.prepare_wallet_schedules(engine.scenario.wallets)
    first, last = engine.postmix_spends.spends
    last.delay_rounds = first.delay_rounds = 3
    engine.current_round = engine.current_block = 0
    position = [0, 5]
    engine._get_current_round = lambda: position[1]
    engine.node.get_block_count = lambda: 100 + position[0]
    engine.update_invoice_payments = Mock()
    engine.update_coinjoins = Mock()
    sent = []

    def send(request, **_kwargs):
        assert request["method"] == "send"
        sent.append(tuple(position))
        client.list_unspent_coins.return_value.pop(0)
        position[:] = [5, 10]
        return {"txid": "out"}

    client._rpc.side_effect = send
    polls = iter([(1, 6), (4, 9), (5, 10), (6, 11), (6, 11)])

    def next_poll(_seconds):
        position[:] = next(polls)

    with patch("manager.engine.wasabi_engine.sleep", next_poll):
        engine.run_engine()
    assert (first.sent["block"], first.sent["round"]) == (4, 9)
    if limit == "neither":
        assert sent == [(4, 9), (5, 10)]
        assert (last.sent["block"], last.sent["round"]) == (5, 10)
    else:
        assert sent == [(4, 9)]
        engine.node.get_new_address.assert_called_once_with()
        assert (last.status, last.attempts) == ("not_due", 0)


def test_sweep_cannot_send_if_settlement_reaches_limit(tmp_path):
    engine, client = setup_wallet(tmp_path)
    engine.update_postmix_spends()
    engine.update_postmix_spends()
    sweep = engine.postmix_spends.spends[-1]
    engine.postmix_spends.spends = [sweep]
    engine.current_round = 79

    def settle(_unspent):
        engine.current_round = 80

    client._wait_for_postmix_settlement = settle
    engine.update_postmix_spends()
    client._rpc.assert_not_called()
    assert (sweep.status, sweep.attempts) == ("not_due", 0)


def test_stop_precedes_unrelated_slow_withdrawal(tmp_path):
    engine, client = setup_wallet(tmp_path)
    client.list_unspent_coins.return_value[0]["anonymityScore"] = 1
    other = Mock()
    other.name = "background"
    engine.clients.append(other)
    background = scenario(tmp_path, wasabi={"postmix_spends": [{"all": True}]})
    engine.prepare_wallet_schedules([*engine.scenario.wallets, *background.wallets])
    engine.current_round = 67
    events = []
    client.stop_coinjoin.side_effect = lambda: events.append(("stop", engine.current_round))

    def slow_payment(*_args):
        events.append(("payment", engine.current_round))
        engine.current_round = 68
        return {"txid": "other", "amount_sats": 5000}

    other.send_mixed_coins.side_effect = slow_payment
    engine.update_postmix_spends()
    assert events == [("stop", 67), ("payment", 67)]
    assert engine.postmix_spends.targets[0].stop_requested_round == 67


@pytest.mark.parametrize("settling", [False, True])
@pytest.mark.parametrize("failures", [2, 3])
def test_target_read_retries_transient_failures_only(tmp_path, settling, failures):
    engine, client = setup_wallet(tmp_path)
    if settling:
        engine.update_postmix_spends()
    info = client.get_wallet_info.return_value
    del client.get_wallet_info, client._rpc
    response = Mock()
    response.json.return_value = {"result": info}
    errors = [requests.Timeout(), requests.ConnectionError(), requests.Timeout()]
    with (
        patch("manager.wasabi_clients.wasabi_client_base.sleep"),
        patch("requests.post", side_effect=[*errors[:failures], response]) as rpc,
    ):
        engine.update_postmix_spends()
    assert [json.loads(c.kwargs["data"])["method"] for c in rpc.call_args_list] == ["getwalletinfo"] * 3
    expected = "ready" if settling else "settling"
    assert engine.postmix_spends.targets[0].status == ("error" if failures == 3 else expected)


def test_target_retries_only_the_failed_output_check(tmp_path):
    engine, client = setup_wallet(tmp_path)
    engine.node.is_unspent.side_effect = [True, requests.Timeout(), requests.ConnectionError(), True]
    with patch("time.sleep"):
        engine.update_postmix_spends()
    assert [c.args for c in engine.node.is_unspent.call_args_list] == [("a", 0), ("b", 1), ("b", 1), ("b", 1)]
    assert engine.postmix_spends.targets[0].status == "settling"
    client.stop_coinjoin.assert_called_once_with()
    client._rpc.assert_not_called()


def test_slow_target_check_cannot_backdate_a_stop_or_authorize_late_payment(tmp_path):
    engine, client = setup_wallet(tmp_path)
    engine.current_round = 66
    engine._get_current_round = Mock(return_value=68)
    engine.update_postmix_spends()
    engine.update_postmix_spends()
    target = engine.postmix_spends.targets[0]
    assert (target.stop_requested_round, target.status) == (68, "timeout")
    client._rpc.assert_not_called()


def test_deadline_stop_does_not_backdate_a_later_observation(tmp_path):
    engine, client = setup_wallet(tmp_path)
    engine.current_round = 67

    def read_coins():
        client.stop_coinjoin.assert_called_once_with()
        engine.current_round = 68
        return client.list_unspent_coins.return_value

    client.list_unspent_coins.side_effect = read_coins
    engine.update_postmix_spends()
    engine.update_postmix_spends()
    target = engine.postmix_spends.targets[0]
    assert (target.stop_requested_round, target.first_eligible_round, target.round) == (67, 68, 68)
    assert target.status == "ready"


def test_run_limit_during_inventory_check_closes_pending_target(tmp_path):
    engine, client = setup_wallet(tmp_path)
    engine.update_postmix_spends()
    engine._get_current_round = Mock(return_value=engine.scenario.rounds)
    engine.update_postmix_spends()
    target = engine.postmix_spends.targets[0]
    assert (target.status, target.round) == ("horizon", None)
    client._rpc.assert_not_called()
