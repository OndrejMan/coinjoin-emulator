"""The ``latest`` Wasabi version: its client and the coordinator-only architecture."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from manager.engine.configuration import ScenarioConfig, WalletConfig, WasabiConfig
from manager.engine.wasabi_engine import WasabiEngine, upstream_builds
from manager.wasabi_backend_factory import (
    BackendArchitecture,
    detect_backend_architecture,
    get_backend_image_names,
)
from manager.wasabi_clients import WasabiClient
from manager.wasabi_clients.wasabi_client_latest import WasabiClientLatest
from manager.wasabi_clients.wasabi_client_v26 import WasabiClientV26
from manager.wasabi_versions import has_backend

CONTAINERS = Path(__file__).resolve().parents[1] / "containers"


def test_only_versions_from_2_7_run_without_a_backend() -> None:
    assert has_backend("2.6.0")
    assert not has_backend("latest")


def test_every_client_version_has_an_image_directory() -> None:
    for version in ("2.6.0", "latest"):
        assert (CONTAINERS / "wasabi-clients" / version / "Dockerfile").is_file()
    assert (CONTAINERS / "wasabi-coordinator" / "latest" / "Config.json").is_file()


@pytest.mark.parametrize(
    ("versions", "architecture"),
    [
        ({"2.0.4"}, BackendArchitecture.LEGACY),
        ({"2.0.5", "2.6.0"}, BackendArchitecture.SPLIT),
        ({"latest"}, BackendArchitecture.COORDINATOR_ONLY),
    ],
)
def test_architecture_follows_the_client_versions(versions: set[str], architecture: BackendArchitecture) -> None:
    assert detect_backend_architecture(versions) == architecture


def test_latest_cannot_share_a_run_with_clients_that_need_a_backend() -> None:
    with pytest.raises(ValueError, match="cannot run together"):
        detect_backend_architecture({"latest", "2.6.0"})


def test_coordinator_only_pulls_no_backend_image() -> None:
    assert get_backend_image_names(BackendArchitecture.COORDINATOR_ONLY) == ["wasabi-coordinator:latest"]


def test_latest_client_authenticates_to_the_json_rpc_server() -> None:
    assert WasabiClient("latest") is WasabiClientLatest
    assert WasabiClient("2.6.0") is WasabiClientV26
    assert WasabiClientV26.rpc_auth is None

    with patch("manager.wasabi_clients.wasabi_client_base.requests.post") as post:
        post.return_value.json.return_value = {"result": {"state": "Ready"}}
        WasabiClientLatest(host="client").get_status()

    assert post.call_args.kwargs["auth"] == ("emulator", "emulator")


def latest_engine() -> WasabiEngine:
    engine = object.__new__(WasabiEngine)
    engine.backend_architecture = BackendArchitecture.COORDINATOR_ONLY
    engine.driver = Mock()
    engine.args = SimpleNamespace(
        image_prefix="",
        btc_node_ip="",
        wasabi_backend_ip="",
        proxy="",
        in_cluster=False,
        control_ip="localhost",
    )
    engine.node = SimpleNamespace(internal_ip="btc-node")
    engine.backend = None
    engine.coordinator = SimpleNamespace(internal_ip="wasabi-coordinator")
    return engine


def test_coordinator_only_infrastructure_has_no_backend() -> None:
    assert latest_engine().infrastructure_names() == ["btc-node", "wasabi-coordinator", "wasabi-client-distributor"]


def test_latest_client_gets_only_the_node_and_the_coordinator() -> None:
    engine = latest_engine()
    engine.scenario = ScenarioConfig("test", 10, 0, "latest", [])
    engine.driver.run.return_value = ("client-ip", {37128: 37132}, None)
    client = Mock(name="wasabi-client-000")
    client.wait_wallet.return_value = True
    engine.init_wasabi_client = Mock(return_value=client)  # type: ignore[method-assign]

    with patch("manager.engine.wasabi_engine.sleep"):
        engine.start_client(0, WalletConfig(funds=[1]))

    assert engine.driver.run.call_args.args[1] == "wasabi-client:latest"
    assert engine.driver.run.call_args.kwargs["env"] == {
        "ADDR_BTC_NODE": "btc-node",
        "ADDR_WASABI_COORDINATOR": "wasabi-coordinator",
    }


def test_coordinator_only_labels_come_from_the_coordinator_log(tmp_path: Path) -> None:
    engine = latest_engine()
    engine.node = Mock()
    engine.node.mine_block.return_value = True
    txid = "c" * 64

    def download(name: str, _source: str, destination: str) -> None:
        assert name == "wasabi-coordinator"
        Path(destination).mkdir(parents=True)
        (Path(destination) / "Logs.txt").write_text(f"Successfully broadcast the coinjoin: {txid}.\n")

    engine.driver.download.side_effect = download

    evidence = engine.store_engine_logs(str(tmp_path))

    assert evidence["complete"] is True
    assert evidence["positive_count"] == 1
    assert evidence["sources"] == ["wasabi-coordinator/Logs.txt"]


def test_a_missing_coordinator_log_makes_coordinator_only_labels_incomplete(tmp_path: Path) -> None:
    engine = latest_engine()
    engine.driver.download.side_effect = RuntimeError("gone")

    evidence = engine.store_engine_logs(str(tmp_path))

    assert evidence["complete"] is False
    assert evidence["reason"] == "could not download Wasabi coordinator logs"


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


@pytest.mark.parametrize("version", ["2.0.5", "2.6.0", "latest"])
@pytest.mark.parametrize("funding", [True, False])
def test_unset_rate_keeps_the_two_block_estimate(version: str, funding: bool) -> None:
    client = WasabiClient(version)(version=version)
    requests: list[dict[str, object]] = []

    def rpc(request: dict[str, object], **_kwargs: object) -> object:
        requests.append(request)
        if request["method"] == "getfeerates":
            return {"2": 144.714, "6": 144.142}
        if request["method"] == "listunspentcoins":
            return [{"txid": "a" * 64, "index": 0, "amount": 100_000, "anonymityScore": 5, "confirmed": True}]
        return {"txid": "b" * 64}

    client._rpc = rpc  # type: ignore[method-assign]  # pylint: disable=protected-access
    if funding:
        client.send([("bcrt1qdestination", 6_606)])
    else:
        client.send_mixed_coins("bcrt1qdestination", 100_000)

    params = requests[-1]["params"]
    assert isinstance(params, dict)
    if version == "latest":
        assert params["feeRate"] == 145
        assert "feeTarget" not in params
    else:
        assert params["feeTarget"] == 2
        assert "feeRate" not in params


@pytest.mark.parametrize("version", ["2.6.0", "latest"])
def test_engine_applies_separate_funding_and_wallet_rates(version: str) -> None:
    engine = latest_engine()
    wallets = [WalletConfig(funds=[6_606], wasabi=WasabiConfig(postmix_fee_rate=5)), WalletConfig(funds=[50_000])]
    engine.scenario = ScenarioConfig("test", 10, 0, version, wallets, distributor_fee_rate=2)
    engine.driver.run.return_value = ("client-ip", {37128: 37132}, None)
    with patch("manager.engine.wasabi_engine.sleep"), patch.object(WasabiClient(version), "wait_wallet", return_value=True):
        engine.start_distributor()
        wallet = engine.start_client(0, wallets[0])
        other = engine.start_client(1, wallets[1])

    assert other.send_fee_rate is None
    coin = {"txid": "a" * 64, "index": 0, "amount": 100_000, "anonymityScore": 5, "confirmed": True}
    for client, rate in ((engine.distributor, 2), (wallet, 5)):
        with patch.object(client, "_rpc", side_effect=[[coin], {"txid": "b" * 64}]) as rpc:
            if client is engine.distributor:
                client.send([("bcrt1qdestination", 6_606)])
            else:
                client.send_mixed_coins("bcrt1qdestination", 100_000)

        assert [call.args[0]["method"] for call in rpc.call_args_list] == ["listunspentcoins", "send"]
        params = rpc.call_args.args[0]["params"]
        assert params["feeRate"] == rate
        assert "feeTarget" not in params
        if client is engine.distributor:
            assert params["payments"] == [{"sendto": "bcrt1qdestination", "amount": 6_606}]
        else:
            assert params["payments"][0]["subtractFee"] is True


def store_upstream_record(data_path: Path, container: str, component: str, ref: str, commit: str) -> None:
    directory = data_path / container / component
    directory.mkdir(parents=True)
    (directory / "wasabi-upstream.json").write_text(
        f'{{"repository": "upstream", "requested": "latest", "ref": "{ref}", "commit": "{commit}"}}\n'
    )


def test_containers_from_one_upstream_build_raise_no_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store_upstream_record(tmp_path, "wasabi-coordinator", "coordinator", "v2.8.5", "a" * 40)
    store_upstream_record(tmp_path, "wasabi-client-000", "client", "v2.8.5", "a" * 40)

    assert upstream_builds(str(tmp_path)) == {f"v2.8.5 ({'a' * 40})": ["wasabi-client-000", "wasabi-coordinator"]}
    latest_engine().review_stored_logs(str(tmp_path))
    assert capsys.readouterr().out == ""


def test_clients_newer_than_the_coordinator_are_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store_upstream_record(tmp_path, "wasabi-coordinator", "coordinator", "v2.8.5", "a" * 40)
    for index in range(3):
        store_upstream_record(tmp_path, f"wasabi-client-{index:03}", "client", "v2.8.6", "b" * 40)

    latest_engine().review_stored_logs(str(tmp_path))

    assert capsys.readouterr().out.splitlines() == [
        "[WARNING] Wasabi containers ran different upstream builds:",
        f"- v2.8.5 ({'a' * 40}): wasabi-coordinator",
        f"- v2.8.6 ({'b' * 40}): wasabi-client-000 and 2 more",
    ]


def test_a_run_without_upstream_records_is_not_reviewed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "wasabi-coordinator" / "coordinator").mkdir(parents=True)

    latest_engine().review_stored_logs(str(tmp_path))

    assert capsys.readouterr().out == ""
