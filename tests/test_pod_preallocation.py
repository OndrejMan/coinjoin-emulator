"""Quota is taken by the final pods, before the first service starts."""

import json
import re
from dataclasses import FrozenInstanceError, asdict
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests
from kubernetes.client.exceptions import ApiException

from manager import resources as resource_model
from manager.driver.kubernetes import START_GATE
from manager.driver.openshift import OpenshiftDriver
from manager.engine.configuration import ScenarioConfig, WalletConfig
from manager.engine.joinmarket_engine import JoinmarketEngine
from manager.engine.wasabi_engine import WasabiEngine
from manager.exceptions import KubernetesResourceQuotaError, PodReservationError, StartupError, StartupQuotaError
from manager.resources import ContainerResources, export_profiles
from manager.wasabi_clients import WasabiClient
from manager.wasabi_versions import get_backend_version, version_at_least
from tests.test_kubernetes_driver_contract import driver
from tests.test_pipeline_contract import load_entrypoint


@pytest.fixture
def cluster(monkeypatch):
    monkeypatch.setenv("COINJOIN_OWNER_POD_NAME", "controller")
    monkeypatch.setenv("COINJOIN_OWNER_POD_UID", "controller-uid")
    monkeypatch.setenv("COINJOIN_OWNER_POD_NAMESPACE", "coinjoin")
    monkeypatch.setenv("COINJOIN_RUN_OWNER", "alice")
    instance = driver(in_cluster=True, run_id="trial")
    api = instance.client

    def create(body, namespace):
        assert namespace == "coinjoin"
        assert body["spec"]["schedulingGates"] == [{"name": START_GATE}]
        assert body["metadata"]["ownerReferences"][0]["uid"] == "controller-uid"
        return SimpleNamespace(
            metadata=SimpleNamespace(uid=body["metadata"]["name"] + "-uid"),
            spec=SimpleNamespace(scheduling_gates=[
                SimpleNamespace(name="external.invalid/wait"), SimpleNamespace(name=START_GATE)
            ]),
        )

    api.create_namespaced_pod.side_effect = create
    api.create_namespaced_service.return_value = SimpleNamespace(
        metadata=SimpleNamespace(uid="service-uid"), spec=SimpleNamespace(cluster_ip="10.0.0.1"),
    )
    api.read_namespaced_pod_status.side_effect = lambda name, namespace: SimpleNamespace(
        metadata=SimpleNamespace(uid=name + "-uid"), status=SimpleNamespace(pod_ip="10.0.0.2"),
    )
    return instance


def engine_for(cluster, version="2.6.0"):
    args = SimpleNamespace(
        image_prefix="test/", btcFolder="", btc_node_arg=["-blocksxor=0"], btc_node_ip="",
        wasabi_backend_ip="", proxy="", in_cluster=True, preallocate_pods=True, no_logs=True,
        run_id="trial", controller_done_marker="", controller_failed_marker="",
    )
    engine = (JoinmarketEngine if version == "joinmarket" else WasabiEngine)(args, cluster)
    engine.versions = {version}
    engine.scenario = ScenarioConfig("test", 10, 0, version, [WalletConfig(funds=[1]) for _ in range(3)])
    return engine


@pytest.mark.parametrize(
    "version,base,client",
    [
        ("2.0.3", ["wasabi-backend", "wasabi-client-distributor"], "wasabi-client-legacy"),
        ("2.0.4", ["wasabi-backend", "wasabi-client-distributor"], "wasabi-client"),
        ("2.6.0", ["wasabi-backend", "wasabi-coordinator", "wasabi-client-distributor"], "wasabi-client"),
        ("latest", ["wasabi-coordinator", "wasabi-client-distributor"], "wasabi-client"),
        ("joinmarket", ["irc-server", "joinmarket-obwatch", "joinmarket-distributor"], "joinmarket-client"),
    ],
)
def test_resource_model_matches_the_pods_and_services_sent_to_kubernetes(cluster, version, base, client):
    engine = engine_for(cluster, version)
    cluster.preallocate([engine.btc_node_container(), *engine.engine_containers()])
    pods = cluster.client.create_namespaced_pod.call_args_list
    services = cluster.client.create_namespaced_service.call_args_list
    model = json.loads((Path(__file__).parents[1] / "manager/resources.json").read_text(encoding="utf-8"))
    version_key = {"2.0.3": "2.0.4"}.get(version, version)
    roles = ["btc-node", *base, *([client] * len(engine.scenario.wallets))]
    for role, pod, service in zip(roles, pods, services, strict=True):
        profile = model["containers"][role]
        profile = profile | next(
            (item for item in profile.get("profiles", []) if version_key in item["versions"]), {}
        )
        cpu, mib = profile["cpu"], profile["memory_mib"]
        cpu_limit = profile.get("cpu_limit", cpu * 1.5)
        container = pod.kwargs["body"]["spec"]["containers"][0]
        assert container["resources"] == {
            "requests": {"cpu": cpu, "memory": f"{mib}Mi"},
            "limits": {"cpu": cpu_limit, "memory": f"{mib * 1.5}Mi"},
        }
        spec = service.kwargs["body"]["spec"]
        assert spec["type"] == "NodePort" and len(spec["ports"]) == profile["node_ports"]


@pytest.mark.parametrize("version", ["2.6.0", "latest"])
@pytest.mark.parametrize("count,limit", [(27, 4), (28, 6), (32, 6), (33, 6)])
@pytest.mark.parametrize("preallocate", [False, True])
def test_coordinator_limit_counts_all_scenario_wallets(cluster, version, count, limit, preallocate):
    engine = engine_for(cluster, version)
    engine.scenario.wallets = [WalletConfig(funds=[1]) for _ in range(count)]
    engine.scenario.wallets[-1].delay_rounds = 2
    node = cluster.service_address("btc-node")
    if preallocate:
        cluster.preallocate([engine.coordinator_container(node)])
    else:
        cluster.client.create_namespaced_pod.side_effect = None
    engine.coordinator_container(node).start(cluster)
    cluster.client.create_namespaced_pod.assert_called_once()
    pod = cluster.client.create_namespaced_pod.call_args.kwargs["body"]
    small_memory = count <= (32 if version == "2.6.0" else 27)
    assert pod["spec"]["containers"][0]["resources"] == {
        "requests": {"cpu": 1 if count <= 27 else 2, "memory": "1024Mi" if small_memory else "2048Mi"},
        "limits": {"cpu": limit, "memory": "1536.0Mi" if small_memory else "3072.0Mi"},
    }


def test_changed_coordinator_tier_cannot_release_an_undersized_reservation(cluster):
    engine = engine_for(cluster)
    engine.scenario.wallets = [WalletConfig(funds=[1]) for _ in range(27)]
    node = cluster.service_address("btc-node")
    cluster.preallocate([engine.coordinator_container(node)])
    engine.scenario.wallets.append(WalletConfig(funds=[1]))
    with pytest.raises(PodReservationError, match="differs from the reserved pod"):
        engine.coordinator_container(node).start(cluster)
    cluster.client.patch_namespaced_pod.assert_not_called()


def test_smaller_requests_preserve_cpu_limits_for_bursts():
    for role, request, limit, memory in [
        ("btc-node", 0.25, 3, 256),
        ("wasabi-backend", 0.25, 3, 640),
        ("wasabi-coordinator", 1, 4, 1024),
        ("wasabi-client-distributor", 0.15, 1.5, 512),
        ("wasabi-client", 0.075, 0.151, 448),
    ]:
        resources = ContainerResources.for_role(role, version="2.6.0", client_count=17)
        assert (resources.cpu_request, resources.cpu_limit) == (request, limit)
        assert (resources.memory_request_mib, resources.memory_limit_mib) == (memory, 1.5 * memory)


def test_container_resources_expose_only_resolved_values():
    resources = ContainerResources.for_role("irc-server")
    assert asdict(resources) == {
        "cpu_request": 0.25, "cpu_limit": 0.375,
        "memory_request_mib": 256, "memory_limit_mib": 384.0,
    }
    assert not hasattr(resources, "LIMIT_MULTIPLIER")
    with pytest.raises(FrozenInstanceError):
        resources.cpu_limit = 10


@pytest.mark.parametrize("count", [27, 28, 32, 33])
def test_exported_profiles_match_size_dependent_pods(cluster, count):
    engine = engine_for(cluster)
    engine.scenario.wallets = [WalletConfig(funds=[1]) for _ in range(count)]
    engine.scenario.wallets[-1].delay_rounds = 2
    cluster.preallocate([
        engine.btc_node_container(),
        engine.backend_container("node"),
        engine.coordinator_container("node"),
        engine.distributor_container({}),
        engine.client_container(0, engine.scenario.wallets[0], {}),
    ])
    model = export_profiles()
    assert model["schema_version"] == 4
    profiles = model["containers"]
    roles = ["btc-node", "wasabi-backend", "wasabi-coordinator", "wasabi-client-distributor", "wasabi-client"]
    for role, call in zip(roles, cluster.client.create_namespaced_pod.call_args_list, strict=True):
        profile = profiles[role]
        first, second = profile["profiles"][:2]
        assert first["max_clients"] == 27 and "2.6.0" in first["versions"]
        assert second["max_clients"] == 32 and second["versions"] == ["2.6.0"]
        expected = first if count <= 27 else second if count <= 32 else profile
        actual = call.kwargs["body"]["spec"]["containers"][0]["resources"]
        assert actual == {k: expected[k] for k in ("requests", "limits")}


@pytest.mark.parametrize("bad", [{"versions": "2.6.0"}, {"versions": []}, {"max_clients": 0}, {"cpus": 1}])
def test_invalid_profile_is_rejected_before_start(bad):
    profile = {"versions": ["2.6.0"], "max_clients": 27, "cpu": 0.25}
    with pytest.raises(ValueError, match="btc-node"):
        resource_model._validate_profile("btc-node", profile | bad)


def test_ordered_profiles_match_exact_versions_and_inherit_only_from_base(monkeypatch):
    base = resource_model._MODEL["containers"]["wasabi-coordinator"]
    monkeypatch.setitem(base, "profiles", [
        {"versions": ["3.0", "latest"], "max_clients": 7, "cpu": 0.5},
        {"versions": ["3.0"], "max_clients": 12, "memory_mib": 896},
    ])
    for version in ("3.0", "latest"):
        first = ContainerResources.for_role("wasabi-coordinator", version=version, client_count=7)
        assert first == ContainerResources(cpu_request=0.5, cpu_limit=6, memory_request_mib=2048, memory_limit_mib=3072)
    second = ContainerResources.for_role("wasabi-coordinator", version="3.0", client_count=8)
    assert second == ContainerResources(cpu_request=2, cpu_limit=6, memory_request_mib=896, memory_limit_mib=1344)
    for version, count in (("3.0", 13), ("3", 1), ("latest", 8)):
        default = ContainerResources.for_role("wasabi-coordinator", version=version, client_count=count)
        assert default == ContainerResources(cpu_request=2, cpu_limit=6, memory_request_mib=2048, memory_limit_mib=3072)


def test_mixed_versions_use_the_shared_service_and_keep_wallet_roles(cluster):
    engine = engine_for(cluster, "2.0.5")
    engine.versions.update({"2.6.0", "2.0.3"})
    engine.scenario.distributor_version = "2.6.0"
    engine.scenario.wallets[0].version = "2.0.3"
    assert engine.backend_container("node").resources.cpu_request == 0.25
    assert engine.client_container(0, engine.scenario.wallets[0], {}).resources.memory_request_mib == 1024
    assert engine.client_container(1, engine.scenario.wallets[1], {}).resources.memory_request_mib == 448


def test_exported_layouts_cover_every_shipped_wasabi_client(cluster):
    versions = Path(__file__).parents[1] / "containers/wasabi-clients"
    rules = export_profiles()["wasabi_versions"]
    for folder in versions.iterdir():
        if not folder.is_dir():
            continue
        version = folder.name
        engine = engine_for(cluster, version)
        rule = next(row for row in rules if version_at_least(version, row["since"]))
        assert rule["service_version"] == get_backend_version(engine.architecture())
        assert rule["backend"] == engine.runs_backend()
        assert rule["coordinator"] == engine.runs_coordinator()
        wallet = engine.scenario.wallets[0]
        assert engine.client_container(0, wallet, {}).resources == ContainerResources.for_role(
            rule["client"], client_count=len(engine.scenario.wallets), version=rule["service_version"]
        )


@pytest.mark.parametrize(
    "role", ["btc-node", "wasabi-backend", "wasabi-coordinator", "wasabi-client-distributor", "wasabi-client"]
)
def test_size_dependent_profile_requires_the_scenario_size(role):
    with pytest.raises(ValueError, match="client count"):
        ContainerResources.for_role(role, version="2.6.0")


def test_openshift_passes_the_explicit_cpu_limit_to_the_pod():
    instance = object.__new__(OpenshiftDriver)
    instance.run_id = None
    instance.in_cluster = False
    instance.pull_secret_path = None
    instance.ensure_service_account = Mock()
    instance._create_and_wait_for_pod = Mock()
    instance.run("btc-node", "node:latest", resources=ContainerResources.for_role("btc-node", version="2.6.0", client_count=17))
    pod = instance._create_and_wait_for_pod.call_args.args[0]
    sizes = pod["spec"]["containers"][0]["resources"]
    assert sizes["requests"]["cpu"] == 0.25
    assert sizes["limits"]["cpu"] == 3


@pytest.mark.parametrize("version,count", [("2.0.3", 6), ("2.6.0", 7), ("latest", 6), ("joinmarket", 7)])
def test_all_pods_precede_first_release_and_only_our_gate_is_removed(cluster, version, count):
    engine = engine_for(cluster, version)
    specs = [engine.btc_node_container(), *engine.engine_containers()]
    cluster.preallocate(specs)
    api = cluster.client
    assert api.create_namespaced_pod.call_count == api.create_namespaced_service.call_count == count
    api.patch_namespaced_pod.assert_not_called()
    api.read_namespaced_pod_status.assert_not_called()
    for spec in specs:
        address, ports, _ = spec.start(cluster)
        assert address == cluster.service_address(spec.name) and ports == spec.options["ports"]
        update = api.patch_namespaced_pod.call_args.kwargs
        assert update["name"] == cluster.resource_name(spec.name)
        assert update["body"] == [
            {"op": "test", "path": "/metadata/uid", "value": update["name"] + "-uid"},
            {"op": "test", "path": "/spec/schedulingGates/1/name", "value": START_GATE},
            {"op": "remove", "path": "/spec/schedulingGates/1"},
        ]
    assert api.patch_namespaced_pod.call_count == api.create_namespaced_pod.call_count == count
    assert api.create_namespaced_service.call_count == count


def test_wasabi_client_uses_the_prepared_service_names(cluster):
    engine = engine_for(cluster)
    cluster.preallocate([engine.btc_node_container(), *engine.engine_containers()])
    engine.node = SimpleNamespace(internal_ip=cluster.service_address("btc-node"))
    engine.backend = SimpleNamespace(internal_ip=cluster.service_address("wasabi-backend"))
    engine.coordinator = SimpleNamespace(internal_ip=cluster.service_address("wasabi-coordinator"))
    engine.init_wasabi_client = Mock()
    with patch("manager.engine.wasabi_engine.sleep"):
        assert engine.start_client(0, engine.scenario.wallets[0]) is not None
    assert cluster.client.create_namespaced_pod.call_count == 7
    assert cluster.client.patch_namespaced_pod.call_count == 1


@pytest.mark.parametrize("version", ["2.0.2", "2.6.0", "latest"])
def test_planning_does_not_repeat_wasabi_privacy_warnings(cluster, version, capsys):
    engine = engine_for(cluster, version)
    engine.scenario.default_anon_score_target = 7
    engine.scenario.default_redcoin_isolation = True
    cluster.preallocate([engine.btc_node_container(), *engine.engine_containers()])
    engine.node = SimpleNamespace(internal_ip=cluster.service_address("btc-node"))
    engine.backend = SimpleNamespace(internal_ip=cluster.service_address("wasabi-backend"))
    engine.coordinator = SimpleNamespace(internal_ip=cluster.service_address("wasabi-coordinator"))
    engine.init_wasabi_client = Mock()
    engine.init_wasabi_client.return_value.get_wallet_info.return_value = {"anonScoreTarget": 7}
    with patch("manager.engine.wasabi_engine.sleep"):
        assert engine.start_client(0, engine.scenario.wallets[0]) is not None
    output = capsys.readouterr().out
    assert output.count("ignored for wallet 0") == (2 if version == "2.0.2" else 1)
    assert "ignored for wallet 1" not in output


@pytest.mark.parametrize("version", ["2.6.0", "latest"])
def test_target_check_retries_without_restarting_the_wallet(cluster, version):
    engine = engine_for(cluster, version)
    engine.scenario.default_anon_score_target = 7
    cluster.preallocate([engine.btc_node_container(), *engine.engine_containers()])
    engine.node = SimpleNamespace(internal_ip=cluster.service_address("btc-node"))
    engine.backend = SimpleNamespace(internal_ip=cluster.service_address("wasabi-backend"))
    engine.coordinator = SimpleNamespace(internal_ip=cluster.service_address("wasabi-coordinator"))
    response = Mock()
    response.json.return_value = {"result": {"anonScoreTarget": 7}}
    with (
        patch.object(WasabiClient(version), "wait_wallet", return_value=True),
        patch("manager.engine.wasabi_engine.sleep"),
        patch("manager.wasabi_clients.wasabi_client_base.sleep"),
        patch("requests.post", side_effect=[requests.ConnectionError(), requests.Timeout(), response]) as rpc,
    ):
        assert engine.start_client(0, engine.scenario.wallets[0]) is not None
    assert [json.loads(c.kwargs["data"])["method"] for c in rpc.call_args_list] == ["getwalletinfo"] * 3
    cluster.client.patch_namespaced_pod.assert_called_once()


@pytest.mark.parametrize("logs", ["disabled", "enabled", "copy_error", "mkdir_error"])
def test_quota_on_last_wallet_releases_batch_without_starting_anything(cluster, tmp_path, logs):
    engine = engine_for(cluster)
    engine.args.no_logs = logs == "disabled"
    engine.run_log = Mock()
    path = tmp_path / "run"
    engine.log_run_path = Mock(return_value=str(path))
    if logs == "copy_error":
        engine.run_log.copy_to.side_effect = OSError("log copy failed")
    if logs == "mkdir_error":
        path.touch()
    engine.prepare_images = Mock()
    engine.start_infrastructure = Mock()
    entrypoint = load_entrypoint()
    entrypoint.args = engine.args
    marker = tmp_path / "failed"
    engine.args.controller_failed_marker = str(marker)
    api = cluster.client
    create = api.create_namespaced_pod.side_effect
    accepted = []

    def reject_last(body, namespace):
        if len(accepted) == 6:
            error = ApiException(status=403)
            error.body = "exceeded quota: requests.cpu"
            raise error
        accepted.append(body["metadata"]["name"])
        return create(body, namespace)

    def owned(name, uid):
        return SimpleNamespace(metadata=SimpleNamespace(
            name=name, uid=uid, owner_references=[SimpleNamespace(uid="controller-uid")],
        ))

    api.create_namespaced_pod.side_effect = reject_last
    api.list_namespaced_pod.side_effect = lambda **_: SimpleNamespace(
        items=[owned(name, name + "-uid") for name in accepted],
    )
    api.list_namespaced_service.side_effect = lambda **_: SimpleNamespace(
        items=[owned(name, "service-uid") for name in accepted],
    )
    assert entrypoint.run_engine(engine, cluster, engine.args) == 1
    assert re.fullmatch("startup-quota-v1:[0-9a-f]{32}\\n", marker.read_text())
    engine.start_infrastructure.assert_not_called()
    api.patch_namespaced_pod.assert_not_called()
    assert api.delete_namespaced_pod.call_count == api.delete_namespaced_service.call_count == 6
    assert "coinjoin.owner=alice" in api.list_namespaced_pod.call_args.kwargs["label_selector"]
    if logs in ("enabled", "copy_error"):
        engine.run_log.copy_to.assert_called_once_with(str(path / "startup.log"))
    else:
        engine.run_log.copy_to.assert_not_called()


def test_cleanup_handles_only_the_current_controller_even_when_run_labels_match(cluster):
    cluster.validate_preallocation()
    api = cluster.client

    def resource(owner):
        return SimpleNamespace(metadata=SimpleNamespace(
            name=owner, uid="resource-uid", owner_references=[SimpleNamespace(uid=owner)],
        ))

    items = [resource("previous-controller"), resource("controller-uid")]
    api.list_namespaced_pod.return_value.items = items
    api.list_namespaced_service.return_value.items = items
    cluster.cleanup()
    for delete in (api.delete_namespaced_pod, api.delete_namespaced_service):
        delete.assert_called_once_with(
            name="controller-uid", namespace="coinjoin", body={"preconditions": {"uid": "resource-uid"}},
        )


def create_error(status, body, retry_after=None):
    error = ApiException(status=status)
    error.body = body
    error.headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return error


@pytest.mark.parametrize("kind", ["pod", "service"])
@pytest.mark.parametrize("version", ["2.6.0", "joinmarket"])
@pytest.mark.parametrize("error,delay", [
    (create_error(409, '{"reason":"Conflict","details":{"kind":"resourcequotas"}}'), 1),
    (create_error(429, "Too Many Requests", "5"), 5),
])
def test_transient_wallet_refusal_retries_only_the_rejected_create(cluster, kind, version, error, delay):
    engine = engine_for(cluster, version)
    specs = [engine.btc_node_container(), *engine.engine_containers()]
    api = cluster.client
    create = getattr(api, f"create_namespaced_{kind}")
    original = create.side_effect

    def reject_last_once(body, namespace):
        if create.call_count == len(specs):
            raise error
        return original(body, namespace) if original else create.return_value

    create.side_effect = reject_last_once
    with patch("manager.driver.kubernetes_requests.sleep") as wait:
        cluster.preallocate(specs)
    wait.assert_called_once_with(delay)
    assert create.call_args_list[-1] == create.call_args_list[-2]
    assert api.create_namespaced_pod.call_count == len(specs) + (kind == "pod")
    assert api.create_namespaced_service.call_count == len(specs) + (kind == "service")
    api.patch_namespaced_pod.assert_not_called()
    specs[-1].start(cluster)
    api.patch_namespaced_pod.assert_called_once()


@pytest.mark.parametrize("error,attempts", [
    (create_error(409, '{"reason":"AlreadyExists","details":{"kind":"pods"}}'), 1),
    (create_error(409, '{"reason":"Conflict","details":{"kind":"pods"}}'), 1),
    (create_error(409, "Conflict"), 1),
    (create_error(429, "busy", "600"), 1),
    (create_error(429, "busy"), 4),
    (TimeoutError("unknown result"), 1),
])
def test_failed_create_keeps_gates_closed_and_reports_startup_error(cluster, tmp_path, error, attempts):
    engine = engine_for(cluster)
    engine.args.no_logs = False
    engine.args.download_btc_data = False
    engine.args.controller_failed_marker = str(tmp_path / "failed")
    engine.log_run_path = Mock(return_value=str(tmp_path))
    engine.run_log = Mock()
    engine.prepare_images = Mock()
    entrypoint = load_entrypoint()
    entrypoint.args = engine.args
    api = cluster.client
    api.create_namespaced_service.side_effect = error
    api.list_namespaced_pod.return_value.items = []
    api.list_namespaced_service.return_value.items = []
    with patch("manager.driver.kubernetes_requests.sleep") as wait:
        assert entrypoint.run_engine(engine, cluster, engine.args) == 1
    assert api.create_namespaced_service.call_count == attempts
    assert wait.call_count == attempts - 1
    api.create_namespaced_pod.assert_called_once()
    api.patch_namespaced_pod.assert_not_called()
    assert "startup-quota" not in (tmp_path / "failed").read_text()
    engine.run_log.copy_to.assert_called_once_with(str(tmp_path / "startup.log"))


def test_missing_gate_and_foreign_denials_are_not_capacity_waits(cluster):
    spec = engine_for(cluster).btc_node_container()
    cluster.client.create_namespaced_pod.side_effect = None
    cluster.client.create_namespaced_pod.return_value.spec.scheduling_gates = []
    with pytest.raises(StartupError, match="did not retain"):
        cluster.preallocate([spec])
    cluster.client.patch_namespaced_pod.assert_not_called()
    denied = ApiException(status=403)
    denied.body = "forbidden: missing permission"
    cluster.client.create_namespaced_pod.side_effect = denied
    with pytest.raises(ApiException):
        cluster.run("new", "image", ports={}, resources=ContainerResources.for_role("btc-node", version="2.6.0", client_count=1))


def test_client_recreate_preserves_quota_error(cluster):
    engine = engine_for(cluster)
    engine.wasabi_service_env = Mock(return_value={})
    denied = ApiException(status=403)
    denied.body = "exceeded quota: requests.cpu"
    cluster.client.create_namespaced_pod.side_effect = denied
    with patch("manager.engine.wasabi_engine.sleep"), pytest.raises(KubernetesResourceQuotaError):
        engine.start_client(0, engine.scenario.wallets[0])


@pytest.mark.parametrize("version", ["2.6.0", "joinmarket"])
def test_standalone_wallet_retries_transient_quota_denial(cluster, version):
    engine = engine_for(cluster, version)
    engine.args.preallocate_pods = False
    engine.create_core_wallet = Mock()
    engine.wasabi_service_env = Mock(return_value={})
    engine.init_wasabi_client = Mock()
    engine.stop_client = Mock()
    cluster.run = Mock(side_effect=[KubernetesResourceQuotaError("quota"), ("wallet", {}, None)])
    with (
        patch("manager.engine.engine_base.sleep"),
        patch("manager.engine.wasabi_engine.sleep"),
        patch("manager.engine.joinmarket_engine.sleep"),
        patch("manager.engine.joinmarket_engine.JoinMarketClientServer.from_wallet"),
    ):
        engine.start_clients(engine.scenario.wallets[:1])
    engine.stop_client.assert_called_once_with(0)
    assert cluster.run.call_count == 2 and len(engine.clients) == 1


@pytest.mark.parametrize("kind", ["pod", "service"])
@pytest.mark.parametrize("status", [403, 422, 503])
def test_watcher_rejection_aborts_the_whole_reservation(cluster, kind, status):
    engine = engine_for(cluster, "joinmarket")
    engine.prepare_images = Mock()
    engine.start_infrastructure = Mock()
    api = cluster.client
    create = getattr(api, f"create_namespaced_{kind}")
    original = create.side_effect

    def reject_watcher(body, namespace):
        if body["metadata"]["labels"]["app"] == "joinmarket-obwatch":
            error = ApiException(status=status)
            error.body = "exceeded quota: requests.cpu" if status == 403 else "watcher rejected"
            raise error
        return original(body, namespace) if original else create.return_value

    create.side_effect = reject_watcher
    with pytest.raises(StartupQuotaError if status == 403 else ApiException):
        engine.run()
    api.patch_namespaced_pod.assert_not_called()
    engine.start_infrastructure.assert_not_called()


def test_rejected_watcher_gate_stops_before_distributor_and_triggers_cleanup(cluster, tmp_path):
    engine = engine_for(cluster, "joinmarket")
    engine.args.download_btc_data = False
    engine.args.controller_failed_marker = str(tmp_path / "failed")
    engine.args.controller_done_marker = str(tmp_path / "done")
    engine.node = Mock()
    engine.prepare_images = Mock()
    engine.start_btc_node = Mock()
    engine.start_distributor = Mock()
    engine.start_clients = Mock()
    cluster.cleanup = Mock()
    cluster.client.patch_namespaced_pod.side_effect = [None, ApiException(status=403)]
    entrypoint = load_entrypoint()
    entrypoint.args = engine.args
    assert entrypoint.run_engine(engine, cluster, engine.args) == 1
    assert (tmp_path / "failed").exists() and not (tmp_path / "done").exists()
    assert cluster.client.patch_namespaced_pod.call_count == 2
    engine.start_distributor.assert_not_called()
    engine.start_clients.assert_not_called()
    cluster.cleanup.assert_called_once()


def test_admitted_watcher_failure_allows_distributor_to_start(cluster, capsys):
    engine = engine_for(cluster, "joinmarket")
    engine.node = Mock()
    engine.start_btc_node = Mock()
    engine.start_distributor = Mock()
    cluster.preallocate([engine.btc_node_container(), *engine.engine_containers()])
    api = cluster.client
    watcher = cluster.resource_name("joinmarket-obwatch")
    read_status = api.read_namespaced_pod_status.side_effect

    def status(name, namespace):
        pod = read_status(name, namespace)
        if name == watcher:
            pod.status = SimpleNamespace(pod_ip=None, phase="Failed", reason="Error", message="watcher exited")
        return pod

    api.read_namespaced_pod_status.side_effect = status
    engine.start_infrastructure()
    assert api.patch_namespaced_pod.call_args.kwargs["name"] == watcher
    assert "watcher exited" in capsys.readouterr().out
    assert engine.obwatch_client is None
    engine.start_distributor.assert_called_once()


def test_standalone_joinmarket_can_continue_without_watcher_on_quota_denial(cluster):
    engine = engine_for(cluster, "joinmarket")
    engine.args.preallocate_pods = False
    engine.node = Mock()
    engine.start_irc_server = Mock()
    engine.start_orderbook_watch = Mock(side_effect=KubernetesResourceQuotaError("quota"))
    engine.start_engine_infrastructure()
    engine.start_orderbook_watch.assert_called_once()
    assert engine.obwatch_client is None


@pytest.mark.parametrize("invalid", ["run", "reuse", "external", "owner", "namespace"])
def test_invalid_preallocation_never_touches_the_namespace(cluster, monkeypatch, tmp_path, invalid):
    engine = engine_for(cluster, "joinmarket")
    engine.prepare_images = Mock()
    engine.args.download_btc_data = ""
    marker = tmp_path / "failed"
    engine.args.controller_failed_marker = str(marker)
    if invalid == "run":
        cluster.run_id = engine.args.run_id = None
    elif invalid == "reuse":
        cluster.reuse_namespace = False
        cluster.client.create_namespace.side_effect = ApiException(status=409)
    elif invalid == "external":
        cluster.in_cluster = False
    elif invalid == "owner":
        monkeypatch.delenv("COINJOIN_OWNER_POD_UID")
    else:
        monkeypatch.setenv("COINJOIN_OWNER_POD_NAMESPACE", "another")
    entrypoint = load_entrypoint()
    entrypoint.args = engine.args
    assert entrypoint.run_engine(engine, cluster, engine.args) == 1
    assert marker.is_file() and "startup-quota" not in marker.read_text()
    assert not cluster.client.mock_calls
    engine.prepare_images.assert_not_called()


@pytest.mark.parametrize("name", ["btc-node", "irc-server"])
def test_sysctl_retry_keeps_the_service_referenced_by_joinmarket_wallets(cluster, name):
    engine = engine_for(cluster, "joinmarket")
    specs = [engine.btc_node_container(), *engine.engine_containers()]
    api = cluster.client
    api.create_namespaced_service.side_effect = [
        SimpleNamespace(metadata=SimpleNamespace(uid=f"service-{i}"), spec=SimpleNamespace(cluster_ip=f"10.0.0.{i}"))
        for i in range(1, len(specs) + 2)
    ]
    cluster.preallocate(specs)
    wallet = api.create_namespaced_pod.call_args.kwargs["body"]
    address = next(a["ip"] for a in wallet["spec"]["hostAliases"] if name in a["hostnames"])
    api.create_namespaced_pod.side_effect = None
    api.create_namespaced_pod.return_value.metadata.uid = "new-uid"
    api.read_namespaced_pod.side_effect = ApiException(status=404)
    api.read_namespaced_service.side_effect = ApiException(status=404)
    api.read_namespaced_pod_status.side_effect = [
        SimpleNamespace(
            metadata=SimpleNamespace(uid=cluster.resource_name(name) + "-uid"),
            status=SimpleNamespace(pod_ip=None, phase="Failed", reason="SysctlForbidden", message=""),
        ),
        SimpleNamespace(metadata=SimpleNamespace(uid="new-uid"), status=SimpleNamespace(pod_ip="10.1.0.2")),
    ]
    next(spec for spec in specs if spec.name == name).start(cluster)
    assert cluster._service_aliases[name] == address
    assert api.create_namespaced_service.call_count == len(specs)
    api.delete_namespaced_service.assert_not_called()
    api.read_namespaced_service.assert_not_called()
    replacement = api.create_namespaced_pod.call_args.kwargs["body"]["spec"]
    assert "schedulingGates" not in replacement and "securityContext" not in replacement
    cluster.stop(name)
    assert api.delete_namespaced_pod.call_args.kwargs["body"]["preconditions"]["uid"] == "new-uid"
    expected_service_uid = "service-1" if name == "btc-node" else "service-2"
    assert api.delete_namespaced_service.call_args.kwargs["body"]["preconditions"]["uid"] == expected_service_uid


@pytest.mark.parametrize("kind", ["pod", "service"])
def test_stop_refuses_to_delete_a_replacement(cluster, kind):
    spec = engine_for(cluster).btc_node_container()
    cluster.preallocate([spec])
    spec.start(cluster)
    api = cluster.client
    api.read_namespaced_pod.side_effect = ApiException(status=404)
    api.read_namespaced_service.side_effect = ApiException(status=404)
    delete = getattr(api, f"delete_namespaced_{kind}")
    delete.side_effect = ApiException(status=409)
    with pytest.raises(PodReservationError):
        cluster.stop(spec.name)
    delete.assert_called_once()
    assert delete.call_args.kwargs["body"]["preconditions"]["uid"]


def test_ip_from_a_replacement_pod_is_not_accepted(cluster):
    spec = engine_for(cluster).btc_node_container()
    cluster.preallocate([spec])
    cluster.client.read_namespaced_pod_status.side_effect = [
        SimpleNamespace(metadata=SimpleNamespace(uid="other"), status=SimpleNamespace(pod_ip="10.1.0.3"))
    ]
    with pytest.raises(PodReservationError):
        spec.start(cluster)


def test_sysctl_delete_conflict_cannot_trigger_an_unconditional_wallet_retry(cluster):
    engine = engine_for(cluster)
    engine.scenario.wallets = engine.scenario.wallets[:1]
    specs = [engine.btc_node_container(), *engine.engine_containers()]
    cluster.preallocate(specs)
    engine.wasabi_service_env = Mock(return_value=specs[-1].options["env"])
    api = cluster.client
    cluster._wait_for_pod_ip = Mock(side_effect=StartupError("SysctlForbidden"))
    api.delete_namespaced_pod.side_effect = ApiException(status=409)
    api.read_namespaced_pod.side_effect = ApiException(status=404)
    api.read_namespaced_service.side_effect = ApiException(status=404)
    with patch("manager.engine.engine_base.sleep"), patch("manager.engine.wasabi_engine.sleep"), pytest.raises(PodReservationError):
        engine.start_clients(engine.scenario.wallets)
    api.delete_namespaced_pod.assert_called_once()
    assert api.delete_namespaced_pod.call_args.kwargs["body"]["preconditions"]["uid"] == (
        cluster.resource_name(specs[-1].name) + "-uid"
    )
    api.delete_namespaced_service.assert_not_called()
    assert api.create_namespaced_pod.call_count == len(specs)


@pytest.mark.parametrize("version", ["2.6.0", "joinmarket"])
@pytest.mark.parametrize("failure", ["patch", "definition"])
def test_failed_reservation_is_not_a_wallet_retry(cluster, version, failure):
    engine = engine_for(cluster, version)
    engine.scenario.wallets = engine.scenario.wallets[:1]
    engine.create_core_wallet = Mock()
    engine.wasabi_service_env = Mock(return_value={
        "ADDR_BTC_NODE": cluster.service_address("btc-node"),
        "ADDR_WASABI_BACKEND": cluster.service_address("wasabi-backend"),
        "ADDR_WASABI_COORDINATOR": cluster.service_address("wasabi-coordinator"),
    })
    specs = [engine.btc_node_container(), *engine.engine_containers()]
    cluster.preallocate(specs)
    if failure == "patch":
        cluster.client.patch_namespaced_pod.side_effect = ApiException(status=403)
    else:
        engine.args.image_prefix = "changed/"
    engine.stop_client = Mock()
    with patch("manager.engine.engine_base.sleep"), patch("manager.engine.wasabi_engine.sleep"), pytest.raises(StartupError):
        engine.start_clients(engine.scenario.wallets)
    engine.stop_client.assert_not_called()
    assert specs[-1].name in cluster._prepared
    assert cluster.client.create_namespaced_pod.call_count == len(specs)
    assert cluster.client.patch_namespaced_pod.call_count == (failure == "patch")
    cluster.client.read_namespaced_pod.assert_not_called()


@pytest.mark.parametrize("version", ["2.6.0", "joinmarket"])
@pytest.mark.parametrize("failure", [PodReservationError, KubernetesResourceQuotaError])
def test_fatal_wallet_error_stops_queued_and_preparing_wallets(cluster, version, failure):
    engine = engine_for(cluster, version)
    engine.scenario.wallets *= 2
    specs = [engine.btc_node_container(), *engine.engine_containers()]
    cluster.preallocate(specs)
    engine.wasabi_service_env = Mock(return_value=specs[-1].options["env"])
    preparing = Event()
    started = []
    original = engine.start_client
    error = failure("first failure")

    def start(index, wallet):
        started.append(index)
        if index == 0:
            assert preparing.wait(3)
            raise error
        return original(index, wallet)

    def pause_before_launch(_):
        preparing.set()
        assert engine._wallet_start_cancelled.wait(3)

    engine.start_client = start
    engine.create_core_wallet = pause_before_launch
    engine.stop_client = Mock()
    cluster.client.patch_namespaced_pod.side_effect = AssertionError("unexpected release")
    with (
        patch("os.cpu_count", return_value=2),
        patch("os.process_cpu_count", return_value=2, create=True),
        patch("manager.engine.wasabi_engine.sleep", side_effect=pause_before_launch),
        pytest.raises(failure) as caught,
    ):
        engine.start_clients(engine.scenario.wallets)
    assert caught.value is error
    assert sorted(started) == [0, 1]
    cluster.client.patch_namespaced_pod.assert_not_called()
    engine.stop_client.assert_not_called()
    assert not engine.clients


@pytest.mark.parametrize("status", [409, 422])
@pytest.mark.parametrize("state", ["shifted", "unchanged", "missing", "replaced", "second_conflict"])
def test_refresh_gate_index_only_on_confirmed_shift(cluster, status, state):
    spec = engine_for(cluster).btc_node_container()
    cluster.preallocate([spec])
    api = cluster.client
    gate = SimpleNamespace(name=START_GATE)
    other = SimpleNamespace(name="another.invalid/wait")
    gates = {"unchanged": [other, gate], "missing": [other]}.get(state, [gate, other])
    uid = "replacement" if state == "replaced" else cluster.resource_name(spec.name) + "-uid"
    api.read_namespaced_pod.return_value = SimpleNamespace(
        metadata=SimpleNamespace(uid=uid), spec=SimpleNamespace(scheduling_gates=gates),
    )
    conflict = ApiException(status=status)
    api.patch_namespaced_pod.side_effect = [conflict, conflict if state == "second_conflict" else None]
    if state == "shifted":
        spec.start(cluster)
    else:
        with pytest.raises(StartupError):
            spec.start(cluster)
        assert spec.name in cluster._prepared
    api.read_namespaced_pod.assert_called_once()
    patches = api.patch_namespaced_pod.call_args_list
    assert len(patches) == (2 if state in ("shifted", "second_conflict") else 1)
    if len(patches) == 2:
        assert patches[1].kwargs["body"] == [
            {"op": "test", "path": "/metadata/uid", "value": uid},
            {"op": "test", "path": "/spec/schedulingGates/0/name", "value": START_GATE},
            {"op": "remove", "path": "/spec/schedulingGates/0"},
        ]


@pytest.mark.parametrize("uid, gated, released", [("same", False, True), ("other", False, False), ("same", True, False)])
def test_lost_patch_response_requires_confirmation_on_the_original_pod(cluster, uid, gated, released):
    spec = engine_for(cluster).btc_node_container()
    cluster.preallocate([spec])
    cluster.client.patch_namespaced_pod.side_effect = TimeoutError()
    cluster.client.read_namespaced_pod.return_value = SimpleNamespace(
        metadata=SimpleNamespace(uid=cluster.resource_name(spec.name) + "-uid" if uid == "same" else "new"),
        spec=SimpleNamespace(scheduling_gates=[SimpleNamespace(name=START_GATE)] if gated else None),
    )
    if released:
        spec.start(cluster)
    else:
        with pytest.raises(StartupError):
            spec.start(cluster)
    assert (spec.name not in cluster._prepared) == released
    cluster.client.create_namespaced_pod.assert_called_once()


@pytest.mark.parametrize("elapsed", [28, 31])
def test_gate_confirmation_shares_the_patch_deadline(cluster, elapsed):
    spec = engine_for(cluster).btc_node_container()
    cluster.preallocate([spec])
    api = cluster.client
    with patch("manager.driver.kubernetes.time.monotonic", return_value=0) as clock:
        def lose_response(**kwargs):
            clock.return_value = elapsed
            raise TimeoutError()

        api.patch_namespaced_pod.side_effect = lose_response
        api.read_namespaced_pod.side_effect = TimeoutError()
        with pytest.raises(StartupError):
            spec.start(cluster)
    connect, read = api.patch_namespaced_pod.call_args.kwargs["_request_timeout"]
    assert 0 < connect and 0 < read and connect + read < 30
    if elapsed < 30:
        connect, read = api.read_namespaced_pod.call_args.kwargs["_request_timeout"]
        assert 0 < connect and 0 < read and connect + read <= 30 - elapsed
    else:
        api.read_namespaced_pod.assert_not_called()


@pytest.mark.parametrize("version,names", [
    ("2.6.0", ["btc-node", "wasabi-client:2.6.0", "wasabi-backend:2.6.0", "wasabi-coordinator:2.6.0"]),
    ("latest", ["btc-node", "wasabi-client:latest", "wasabi-coordinator:latest"]),
    ("joinmarket", ["btc-node", "irc-server", "joinmarket-client-server"]),
])
def test_all_pods_use_locked_images_including_delayed_clients(cluster, version, names):
    engine = engine_for(cluster, version)
    engine.args.image_prefix = "ghcr.io/test/"
    locked = {name: f"ghcr.io/test/{name.split(':')[0]}@sha256:{i:064x}" for i, name in enumerate(names)}
    engine.args.pod_images = load_entrypoint().pod_images(json.dumps(locked))
    cluster.preallocate([engine.btc_node_container(), *engine.engine_containers()])
    pods = [call.kwargs["body"] for call in cluster.client.create_namespaced_pod.call_args_list]
    assert {pod["spec"]["containers"][0]["image"] for pod in pods} == set(locked.values())
    del engine.args.pod_images["btc-node"]
    with pytest.raises(ValueError, match="missing btc-node"):
        engine.btc_node_container()
