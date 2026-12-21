"""A resource change belongs to one emulation, even on the preallocation path."""

import json

import pytest

from manager.engine.configuration import WalletConfig
from manager.pod_overrides import record
from manager.resources import pod_resources
from tests.test_pipeline_contract import load_entrypoint
from tests.test_pod_preallocation import cluster, engine_for  # noqa: F401


@pytest.mark.parametrize("count", [17, 27, 28])
def test_override_only_changes_requested_fields(cluster, count, tmp_path):  # noqa: F811
    engine = engine_for(cluster)
    engine.scenario.wallets = [WalletConfig(funds=[1], delay_rounds=2) for _ in range(count)]
    original = engine.container_resources("wasabi-client")
    before = engine.scenario.to_dict()
    text = json.dumps({
        "wasabi-client": {"cpu_request": 0.051, "memory_request_mib": 400},
        "btc-node": {"cpu_limit": 5},
    })
    parsed = load_entrypoint().build_parser().parse_args(["--driver", "kubernetes", "run", "--pod-resources", text])
    engine.configure_pod_resources(parsed.pod_resources)
    specs = [engine.btc_node_container(), *engine.engine_containers()]
    cluster.preallocate(specs)
    calls = cluster.client.create_namespaced_pod.call_args_list
    assert len(calls) == count + 4
    assert specs[0].resources.cpu_limit == 5
    for spec, call in zip(specs[-count:], calls[-count:], strict=True):
        sizes = call.kwargs["body"]["spec"]["containers"][0]["resources"]
        assert sizes["requests"] == {"cpu": 0.051, "memory": "400Mi"}
        assert sizes["limits"] == pod_resources(original)["limits"]
        assert spec.resources == engine.container_resources("wasabi-client")
    assert engine.scenario.to_dict() == before
    assert engine_for(cluster).btc_node_container().resources.cpu_limit != 5
    record(str(tmp_path), {key: engine.container_resources(key) for key in engine.pod_resource_roles()})
    saved = json.loads((tmp_path / "pod_resources.json").read_text())
    assert saved["wasabi-client"] == pod_resources(specs[-1].resources)
    assert set(saved) == engine.pod_resource_roles()


def test_joinmarket_and_mixed_clients(cluster):  # noqa: F811
    engine = engine_for(cluster, "joinmarket")
    engine.configure_pod_resources('{"joinmarket-client":{"memory_limit_mib":200}}')
    assert engine.wallet_container("jcs-000", 28184).resources.memory_limit_mib == 200
    assert engine.watcher_container().resources.memory_limit_mib != 200
    engine = engine_for(cluster)
    engine.scenario.wallets[0].version = "2.0.3"
    engine.configure_pod_resources('{"wasabi-client-legacy":{"cpu_request":0.2}}')
    assert engine.client_container(0, engine.scenario.wallets[0], {}).resources.cpu_request == 0.2
    assert engine.client_container(1, engine.scenario.wallets[1], {}).resources.cpu_request != 0.2


@pytest.mark.parametrize("invalid", [
    "[]", "not-json", '{"Job":{"cpu_request":1}}', '{"wasabi-client":{}}',
    '{"wasabi-client":{"cpu_request":0.0005}}', '{"wasabi-client":{"cpu_request":true}}',
    '{"wasabi-client":{"cpu_request":NaN}}', '{"wasabi-client":{"memory_request_mib":12.5}}',
    '{"wasabi-client":{"memory_limit_mib":1}}', '{"wasabi-client":{"cpu_request":1}}',
    '{"wasabi-client":{"memory_request_mib":0}}', '{"wasabi-client":{"node_ports":3}}',
    '{"wasabi-backend":{"cpu_limit":3}}',
])
def test_invalid_or_inactive_override_has_no_side_effects(cluster, invalid):  # noqa: F811
    engine = engine_for(cluster, "latest")
    with pytest.raises(ValueError):
        engine.configure_pod_resources(invalid)
    cluster.client.create_namespaced_pod.assert_not_called()
