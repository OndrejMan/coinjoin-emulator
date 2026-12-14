#!/usr/bin/env bash
# Only the disposable cluster below. Never use the caller's current kubeconfig.
set -euo pipefail
cd "$(dirname "$0")/.."
work=$(mktemp -d)
name="cj-gates-${work##*.}"
name=${name,,}
export KUBECONFIG="$work/kubeconfig"
export KUBERNETES_IMAGE_PULL_POLICY=Never
export TEST_IMAGE=python:3.12-slim-bookworm
docker image inspect "$TEST_IMAGE" >/dev/null
port=$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
trap 'k3d cluster delete "$name" >/dev/null' EXIT
k3d cluster create "$name" --agents 0 --no-lb --api-port "127.0.0.1:$port" \
    --kubeconfig-update-default=false --kubeconfig-switch-context=false \
    --k3s-arg '--disable=traefik,servicelb,metrics-server@server:*' --wait --timeout 120s
k3d kubeconfig get "$name" >"$KUBECONFIG"
test "$(kubectl config current-context)" = "k3d-$name"
k3d image import "$TEST_IMAGE" -c "$name"
kubectl wait node --all --for=condition=Ready --timeout=120s
kubectl create namespace gate-smoke
kubectl -n gate-smoke create quota budget --hard=requests.cpu=100m
kubectl -n gate-smoke wait resourcequota/budget --for=jsonpath='{.status.hard}' --timeout=60s
timeout 140 .venv/bin/python -B - <<'PY'
import os
import time
from unittest.mock import patch
from manager.driver import ContainerSpec
from manager.driver.kubernetes import KubernetesDriver, START_GATE
from manager.exceptions import KubernetesResourceQuotaError

ns = "gate-smoke"
driver = KubernetesDriver(ns, reuse_namespace=True, run_id="gates")
driver.in_cluster = True  # only endpoints and ownership, client already uses the local k3d config
api = driver.client

def container(name, cpu=0.04):
    return ContainerSpec(name, os.environ["TEST_IMAGE"], cpu=cpu, memory=32,
                         ports={8080: 8080}, run_as_user=1000, command=["sleep", "180"])

def wait_for(predicate):
    for _ in range(90):
        if predicate():
            return
        time.sleep(0.25)
    raise AssertionError("timed out waiting for " + str(predicate))

owner = driver._manifest(container("owner", 0.01))
owner["metadata"] = {"name": "controller"}
parent = api.create_namespaced_pod(namespace=ns, body=owner)
os.environ.update(COINJOIN_OWNER_POD_NAME=parent.metadata.name,
                  COINJOIN_OWNER_POD_UID=parent.metadata.uid,
                  COINJOIN_OWNER_POD_NAMESPACE=ns)
first, second, third = (container(x) for x in ("node", "wallet", "overflow"))

def usage():
    return api.read_namespaced_resource_quota("budget", ns).status.used.get("requests.cpu")

def pod(spec):
    return api.read_namespaced_pod(driver.resource_name(spec.name), ns)

def gated(spec):
    p = pod(spec)
    return not p.spec.node_name and [g.name for g in p.spec.scheduling_gates] == [START_GATE]

try:
    driver.preallocate([first, second, third])
    raise AssertionError("the last pod should have exceeded 100m")
except KubernetesResourceQuotaError:
    assert gated(first) and gated(second)
    wait_for(lambda: usage() == "90m")
    print("Quota charged for both unscheduled pods. Third rejected.")
    driver.cleanup()
    wait_for(lambda: usage() == "10m")
    wait_for(lambda: not api.list_namespaced_service(ns).items)
    print("Partial batch released. Only owner remains.")

driver = KubernetesDriver(ns, reuse_namespace=True, run_id="gates")
driver.in_cluster = True
driver.preallocate([third])
assert gated(third)
driver.stop(third.name)
wait_for(lambda: usage() == "10m")
assert not api.list_namespaced_service(ns).items
print("Stopped a gated component and recovered its quota and Service.")

driver = KubernetesDriver(ns, reuse_namespace=True, run_id="gates")
driver.in_cluster = True
create = driver.client.create_namespaced_pod

def admit_with_extra_gate(body, namespace):
    if body["metadata"]["name"] == driver.resource_name(second.name):
        body["spec"]["schedulingGates"].insert(0, {"name": "example.org/wait"})
    return create(body=body, namespace=namespace)

with patch.object(driver.client, "create_namespaced_pod", side_effect=admit_with_extra_gate):
    driver.preallocate([first, second])
assert pod(second).spec.scheduling_gates[0].name == "example.org/wait"
api.patch_namespaced_pod(driver.resource_name(second.name), ns, [
    {"op": "remove", "path": "/spec/schedulingGates/0"},
])
assert gated(first) and gated(second)
uids = [pod(item).metadata.uid for item in (first, second)]
first.start(driver)
assert gated(second)
second.start(driver)
wait_for(lambda: all(pod(item).status.phase == "Running" for item in (first, second)))
assert uids == [pod(item).metadata.uid for item in (first, second)]
assert usage() == "90m"
print("Both pods running after a gate shift, same UIDs, no quota handoff.")
PY
