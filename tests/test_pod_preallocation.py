"""Quota is taken by the final pods, before the first service starts."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from kubernetes.client.exceptions import ApiException

from manager.engine.configuration import ScenarioConfig, WalletConfig
from manager.engine.wasabi_engine import WasabiEngine
from manager.exceptions import KubernetesResourceQuotaError
from tests.test_kubernetes_driver_contract import driver


@pytest.fixture
def cluster(monkeypatch):
    monkeypatch.setenv("COINJOIN_OWNER_POD_NAME", "controller")
    monkeypatch.setenv("COINJOIN_OWNER_POD_UID", "controller-uid")
    monkeypatch.setenv("COINJOIN_OWNER_POD_NAMESPACE", "coinjoin")
    monkeypatch.setenv("COINJOIN_RUN_OWNER", "alice")
    instance = driver(in_cluster=True, run_id="trial")
    return instance


def engine_for(cluster, version="2.6.0"):
    args = SimpleNamespace(
        image_prefix="test/", btcFolder="", btc_node_arg=["-blocksxor=0"], btc_node_ip="",
        wasabi_backend_ip="", proxy="", in_cluster=True, preallocate_pods=True, no_logs=True,
        run_id="trial", controller_done_marker="", controller_failed_marker="",
    )
    engine = WasabiEngine(args, cluster)
    engine.versions = {version}
    engine.scenario = ScenarioConfig("test", 10, 0, version, [WalletConfig(funds=[1]) for _ in range(3)])
    return engine


def test_client_recreate_preserves_quota_error(cluster):
    engine = engine_for(cluster)
    engine.wasabi_service_env = Mock(return_value={})
    denied = ApiException(status=403)
    denied.body = "exceeded quota: requests.cpu"
    cluster.client.create_namespaced_pod.side_effect = denied
    with patch("manager.engine.wasabi_engine.sleep"), pytest.raises(KubernetesResourceQuotaError):
        engine.start_client(0, engine.scenario.wallets[0])
