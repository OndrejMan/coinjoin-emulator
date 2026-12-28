"""Scenario file parsing contracts."""

import json
from pathlib import Path

import pytest

from manager.engine.configuration import JoinMarketRole, ScenarioConfig


def load_scenario(tmp_path: Path, scenario: dict[str, object]) -> ScenarioConfig:
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(scenario), encoding="utf-8")
    return ScenarioConfig.from_json_config(path)


def base_scenario(wallet: dict[str, object]) -> dict[str, object]:
    return {
        "name": "test",
        "rounds": 1,
        "blocks": 0,
        "default_version": "joinmarket",
        "wallets": [wallet],
    }


def test_nested_wasabi_config_round_trips(tmp_path: Path) -> None:
    config = load_scenario(
        tmp_path,
        base_scenario(
            {
                "funds": [1000],
                "wasabi": {"anon_score_target": 42, "redcoin_isolation": True},
            }
        ),
    )

    reloaded = load_scenario(tmp_path, config.to_dict())

    assert reloaded.wallets[0].wasabi == config.wallets[0].wasabi


def test_optional_wasabi_fee_rates_round_trip(tmp_path: Path) -> None:
    scenario = base_scenario({"funds": [6606], "wasabi": {"postmix_spends": [{"all": True}]}})
    scenario["default_version"] = "2.6.0"
    stored = load_scenario(tmp_path, scenario).to_dict()
    assert "distributor_fee_rate" not in stored
    assert "postmix_fee_rate" not in stored["wallets"][0]["wasabi"]
    stored["distributor_fee_rate"] = 2
    stored["wallets"][0]["wasabi"]["postmix_fee_rate"] = 5
    config = load_scenario(tmp_path, stored)
    assert config.distributor_fee_rate == 2
    assert config.wallets[0].wasabi.postmix_fee_rate == 5
    assert config.to_dict() == stored
    with pytest.raises(ValueError, match="distributor_fee_rate"):
        config.validate_for_engine("joinmarket")


@pytest.mark.parametrize("rate", [True, 0, -1, 1.5, "2", 10_001])
def test_invalid_wasabi_fee_rates_are_rejected(tmp_path: Path, rate: object) -> None:
    scenario = base_scenario({"funds": [6606], "wasabi": {"postmix_fee_rate": rate}})
    scenario["default_version"] = "2.6.0"
    with pytest.raises(ValueError, match="postmix_fee_rate"):
        load_scenario(tmp_path, scenario)
    with pytest.raises(ValueError, match="distributor_fee_rate"):
        load_scenario(tmp_path, {**scenario, "distributor_fee_rate": rate})


def test_fee_rates_require_support_in_the_sending_client(tmp_path: Path) -> None:
    scenario = base_scenario({"funds": [6606], "version": "2.0.5", "wasabi": {"postmix_fee_rate": 5}})
    scenario["default_version"] = "2.6.0"
    with pytest.raises(ValueError, match="postmix_fee_rate requires Wasabi"):
        load_scenario(tmp_path, scenario)
    with pytest.raises(ValueError, match="distributor_fee_rate requires Wasabi"):
        load_scenario(tmp_path, {**scenario, "distributor_version": "2.0.4", "distributor_fee_rate": 2})


def test_optional_description_is_metadata_and_does_not_change_engine_validation(tmp_path: Path) -> None:
    scenario = base_scenario({"funds": [1000]})
    scenario["description"] = "A human-facing catalogue label"
    scenario["category"] = "liquidity"

    config = load_scenario(tmp_path, scenario)

    assert config.description == scenario["description"]
    assert config.to_dict()["description"] == scenario["description"]
    assert config.category == scenario["category"]
    assert config.to_dict()["category"] == scenario["category"]
    config.validate_for_engine("wasabi")


def test_unread_top_level_keys_are_stored_with_the_run(tmp_path: Path) -> None:
    scenario = base_scenario({"funds": [1000]})
    scenario["liquidity_groups"] = {"split-whale": [0]}
    scenario["generator"] = {"program": "genscen_joinmarket.py", "arguments": {"seed": 7}}

    stored = load_scenario(tmp_path, scenario).to_dict()

    assert stored["liquidity_groups"] == scenario["liquidity_groups"]
    assert stored["generator"] == scenario["generator"]
    assert "extra_fields" not in stored
    assert "extra_fields" not in load_scenario(tmp_path, base_scenario({"funds": [1000]})).to_dict()


def test_description_must_be_a_string_when_present(tmp_path: Path) -> None:
    scenario = base_scenario({"funds": [1000]})
    scenario["description"] = 42

    with pytest.raises(ValueError, match="description must be a string"):
        load_scenario(tmp_path, scenario)


def test_category_must_be_a_non_empty_string_when_present(tmp_path: Path) -> None:
    scenario = base_scenario({"funds": [1000]})
    scenario["category"] = ""

    with pytest.raises(ValueError, match="category must be a non-empty string"):
        load_scenario(tmp_path, scenario)


@pytest.mark.parametrize("field", ["anon_score_target", "redcoin_isolation"])
def test_flat_wasabi_settings_are_rejected(tmp_path: Path, field: str) -> None:
    with pytest.raises(ValueError, match="flat Wasabi wallet settings"):
        load_scenario(tmp_path, base_scenario({"funds": [1000], field: "legacy"}))


def test_nested_joinmarket_experiment_config_round_trips(tmp_path: Path) -> None:
    config = load_scenario(
        tmp_path,
        base_scenario(
            {
                "funds": [1000],
                "joinmarket": {
                    "role": "maker",
                    "offers": [{"ordertype": "sw0reloffer", "minsize": 1000}],
                    "tumbler_options": {"mixdepthcount": 3},
                    "time_between_rounds": 4,
                    "coinjoin_timeout_blocks": 12,
                    "fidelity_bond": {"enabled": True},
                    "max_coinjoins": 2,
                },
            }
        ),
    )

    joinmarket = load_scenario(tmp_path, config.to_dict()).wallets[0].joinmarket

    assert joinmarket is not None
    assert joinmarket.role is JoinMarketRole.MAKER
    assert joinmarket.offers == [{"ordertype": "sw0reloffer", "minsize": 1000}]
    assert joinmarket.coinjoin_timeout_blocks == 12
    assert joinmarket.fidelity_bond == {"enabled": True}
    assert joinmarket.max_coinjoins == 2


def test_invalid_joinmarket_role_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="invalid JoinMarket role"):
        load_scenario(tmp_path, base_scenario({"funds": [1000], "joinmarket": {"role": "observer"}}))


@pytest.mark.parametrize(
    "field",
    ["type", "offers", "tumbler_options", "time_between_rounds", "coinjoin_timeout_blocks", "fidelity_bond", "max_coinjoins"],
)
def test_flat_joinmarket_settings_are_rejected(tmp_path: Path, field: str) -> None:
    with pytest.raises(ValueError, match="flat JoinMarket wallet settings"):
        load_scenario(tmp_path, base_scenario({"funds": [1000], field: "legacy"}))


@pytest.mark.parametrize("timeout_blocks", [0, -1, True, "8"])
def test_joinmarket_timeout_must_be_a_positive_integer(tmp_path: Path, timeout_blocks: object) -> None:
    with pytest.raises(ValueError, match="coinjoin_timeout_blocks"):
        load_scenario(
            tmp_path,
            base_scenario(
                {
                    "funds": [1000],
                    "joinmarket": {
                        "role": "taker",
                        "coinjoin_timeout_blocks": timeout_blocks,
                    },
                }
            ),
        )


def test_joinmarket_engine_requires_explicit_roles(tmp_path: Path) -> None:
    config = load_scenario(tmp_path, base_scenario({"funds": [1000]}))

    config.validate_for_engine("wasabi")
    with pytest.raises(ValueError, match="explicit maker/taker role"):
        config.validate_for_engine("joinmarket")


def test_round_limited_tumbler_requires_a_block_limit(tmp_path: Path) -> None:
    settings = {"tumbler_options": {"mixdepthcount": 3}}
    wallet = {"joinmarket": {"role": "taker", **settings}}
    config = load_scenario(tmp_path, base_scenario({"funds": [1000], **wallet}))

    with pytest.raises(ValueError, match="require blocks > 0"):
        config.validate_for_engine("joinmarket")

    config.blocks = 30
    config.validate_for_engine("joinmarket")


def test_regular_taker_can_still_use_only_a_round_limit(tmp_path: Path) -> None:
    config = load_scenario(tmp_path, base_scenario({"funds": [1000], "joinmarket": {"role": "taker"}}))
    config.validate_for_engine("joinmarket")


def test_postmix_spend_schedule_round_trips(tmp_path: Path) -> None:
    spends = [
        {"value": 50_000_000, "delay_rounds": 12},
        {"all": True, "delay_blocks": 30, "delay_rounds": 20, "min_anon_score": 5},
        {"value": 19_800_000, "coin_selection": "amount"},
        {"value": 1_000},
    ]
    config = load_scenario(tmp_path, base_scenario({"funds": [1000], "wasabi": {"postmix_spends": spends}}))

    reloaded = load_scenario(tmp_path, config.to_dict()).wallets[0].wasabi

    assert reloaded is not None
    assert reloaded.postmix_spends == config.wallets[0].wasabi.postmix_spends
    assert [spend.all for spend in reloaded.postmix_spends] == [False, True, False, False]
    assert reloaded.postmix_spends[0].value == 50_000_000
    assert reloaded.postmix_spends[1].min_anon_score == 5
    assert [spend.coin_selection for spend in reloaded.postmix_spends] == ["anon_score", "anon_score", "amount", "anon_score"]


@pytest.mark.parametrize(
    ("spend", "message"),
    [
        ({"delay_rounds": 3}, "exactly one of 'value' and 'all'"),
        ({"value": 1000, "all": True}, "exactly one of 'value' and 'all'"),
        ({"value": 0}, "positive integer of satoshis"),
        ({"value": True}, "positive integer of satoshis"),
        ({"all": "yes"}, "must be a boolean"),
        ({"all": True, "delay_rounds": -1}, "delay_rounds must be a non-negative integer"),
        ({"all": True, "min_anon_score": 0}, "min_anon_score must be a positive number"),
        ({"value": 1000, "coin_selection": None}, "coin_selection must be one of: anon_score, amount"),
        ({"value": 1000, "coin_selection": ""}, "coin_selection must be one of: anon_score, amount"),
        ({"value": 1000, "coin_selection": "fifo"}, "coin_selection must be one of: anon_score, amount"),
        ({"all": True, "destination": "x"}, "unknown fields: destination"),
    ],
)
def test_invalid_postmix_spends_are_rejected(tmp_path: Path, spend: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        load_scenario(tmp_path, base_scenario({"funds": [1000], "wasabi": {"postmix_spends": [spend]}}))


@pytest.mark.parametrize("wasabi", [{"postmix_spends": [{"all": True}]}, {"anon_score_target": 5}])
def test_wasabi_settings_are_rejected_for_joinmarket(tmp_path: Path, wasabi: dict[str, object]) -> None:
    wallet = {"funds": [1000], "joinmarket": {"role": "taker"}, "wasabi": wasabi}
    config = load_scenario(tmp_path, base_scenario(wallet))

    config.validate_for_engine("wasabi")
    with pytest.raises(ValueError, match="ignored by the JoinMarket engine; remove them at indexes: 0"):
        config.validate_for_engine("joinmarket")


def test_joinmarket_postmix_spends_round_trip_with_amount_selection(tmp_path: Path) -> None:
    spends = [{"value": 120_000, "delay_rounds": 4}, {"all": True, "delay_blocks": 30}]
    wallet = {"funds": [1000], "joinmarket": {"role": "maker", "postmix_spends": spends}}
    config = load_scenario(tmp_path, base_scenario(wallet))

    reloaded = load_scenario(tmp_path, config.to_dict()).wallets[0].joinmarket

    assert reloaded is not None and reloaded.postmix_spends == config.wallets[0].joinmarket.postmix_spends
    assert [spend.coin_selection for spend in reloaded.postmix_spends] == ["amount", "amount"]
    assert [spend.min_anon_score for spend in reloaded.postmix_spends] == [None, None]
    config.validate_for_engine("joinmarket")


@pytest.mark.parametrize(
    ("spend", "message"),
    [
        ({"all": True, "min_anon_score": 5}, "cannot set min_anon_score: its coins have no anonymity score"),
        ({"value": 1000, "coin_selection": "anon_score"}, "JoinMarket postmix spend 0 coin_selection must be one of: amount"),
        ({"delay_rounds": 3}, "exactly one of 'value' and 'all'"),
    ],
)
def test_invalid_joinmarket_postmix_spends_are_rejected(tmp_path: Path, spend: dict[str, object], message: str) -> None:
    wallet = {"funds": [1000], "joinmarket": {"role": "taker", "postmix_spends": [spend]}}
    with pytest.raises(ValueError, match=message):
        load_scenario(tmp_path, base_scenario(wallet))


@pytest.mark.parametrize("version", ["2.6.0", "latest"])
def test_wallet_target_precedence_and_round_trip(tmp_path: Path, version: str) -> None:
    data = base_scenario({"funds": [100000], "wasabi": {"anon_score_target": "35"}})
    data.update(default_version=version, default_anon_score_target=1_000_000)
    data["wallets"].extend([
        {"funds": [100000], "wasabi": {"redcoin_isolation": True, "anon_score_target": None}},
        {"funds": [100000]},
        {"funds": [100000], "version": "2.0.5", "wasabi": {"anon_score_target": "007"}},
        {"funds": [100000], "version": "2.0.5", "wasabi": {"redcoin_isolation": True}},
    ])
    scenario = load_scenario(tmp_path, data)
    reloaded = load_scenario(tmp_path, scenario.to_dict())
    assert [reloaded.wallet_target(w) for w in reloaded.wallets] == [35, 1_000_000, 1_000_000, "007", None]


@pytest.mark.parametrize("target", [-1, 0, 1, 2.5, True, "bad", 2**31, "2147483648"])
@pytest.mark.parametrize("use_default", [False, True])
@pytest.mark.parametrize("version", ["2.6.0", "latest"])
def test_invalid_target_fails_before_client_startup(
    tmp_path: Path, target: object, use_default: bool, version: str
) -> None:
    wallet = {"funds": [100000], "version": version}
    data = base_scenario(wallet)
    data["default_version"] = "2.0.5"
    if use_default:
        data["default_anon_score_target"] = target
    else:
        wallet["wasabi"] = {"anon_score_target": target}
    with pytest.raises(ValueError, match="anon_score_target must be an integer from 2 to 2147483647"):
        load_scenario(tmp_path, data)
