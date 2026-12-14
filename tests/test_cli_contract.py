"""Command-line contract the pipeline launcher relies on."""

import importlib.util
import runpy
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest

ENTRYPOINT = Path(__file__).resolve().parents[1] / "manager.py"


def load_entrypoint() -> ModuleType:
    spec = importlib.util.spec_from_file_location("manager_entrypoint", ENTRYPOINT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse(*argv: str):
    return load_entrypoint().build_parser().parse_args(list(argv))


def test_preallocation_rejects_an_unsupported_driver_before_connecting(monkeypatch, tmp_path):
    from manager.driver import docker

    marker = tmp_path / "failed"
    monkeypatch.setenv("COINJOIN_K8S_PREALLOCATE", "1")
    monkeypatch.setattr(sys, "argv", [str(ENTRYPOINT), "run", "--controller-failed-marker", str(marker)])
    driver = Mock(side_effect=AssertionError("unexpected driver construction"))
    monkeypatch.setattr(docker, "DockerDriver", driver)
    with pytest.raises(SystemExit) as error:
        runpy.run_path(str(ENTRYPOINT), run_name="__main__")
    assert error.value.code != 0 and marker.is_file()
    driver.assert_not_called()


@pytest.mark.parametrize("in_cluster", [False, True])
@pytest.mark.parametrize("service_host", [None, "10.43.0.1"])
def test_driver_mode_is_selected_only_by_the_explicit_flag(monkeypatch, in_cluster, service_host):
    from manager.driver import kubernetes

    if service_host is None:
        monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    else:
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", service_host)
    argv = [str(ENTRYPOINT), "--driver", "kubernetes"]
    if in_cluster:
        argv.append("--in-cluster")
    argv.append("run")
    monkeypatch.setattr(sys, "argv", argv)
    # Stop at driver construction so the real CLI runs without cluster access.
    driver = Mock(side_effect=RuntimeError("driver construction reached"))
    monkeypatch.setattr(kubernetes, "KubernetesDriver", driver)

    with pytest.raises(RuntimeError, match="driver construction reached"):
        runpy.run_path(str(ENTRYPOINT), run_name="__main__")

    assert driver.call_args.kwargs["in_cluster"] is in_cluster


def test_podman_receives_the_requested_namespace_and_run_id(monkeypatch) -> None:
    from manager.driver import podman

    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(ENTRYPOINT),
            "--driver",
            "podman",
            "run",
            "--namespace",
            "experiment-a",
            "--run-id",
            "run-42",
        ],
    )
    driver = Mock(side_effect=RuntimeError("driver construction reached"))
    monkeypatch.setattr(podman, "PodmanDriver", driver)

    with pytest.raises(RuntimeError, match="driver construction reached"):
        runpy.run_path(str(ENTRYPOINT), run_name="__main__")

    driver.assert_called_once_with("experiment-a", "run-42")


def test_docker_receives_the_requested_namespace_and_run_id(monkeypatch) -> None:
    from manager.driver import docker

    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(ENTRYPOINT),
            "--driver",
            "docker",
            "run",
            "--namespace",
            "experiment-a",
            "--run-id",
            "run-42",
        ],
    )
    driver = Mock(side_effect=RuntimeError("driver construction reached"))
    monkeypatch.setattr(docker, "DockerDriver", driver)

    with pytest.raises(RuntimeError, match="driver construction reached"):
        runpy.run_path(str(ENTRYPOINT), run_name="__main__")

    driver.assert_called_once_with("experiment-a", "run-42")


def test_the_distributor_startup_timeout_defaults_to_the_engine_constant() -> None:
    from manager.engine.wasabi_engine import DEFAULT_DISTRIBUTOR_STARTUP_TIMEOUT

    assert parse("run").distributor_startup_timeout == DEFAULT_DISTRIBUTOR_STARTUP_TIMEOUT


def test_the_distributor_startup_timeout_can_be_set_on_the_command_line() -> None:
    assert parse("run", "--distributor-startup-timeout", "1500").distributor_startup_timeout == 1500


def test_the_environment_does_not_override_the_distributor_startup_timeout(monkeypatch) -> None:
    from manager.engine.wasabi_engine import DEFAULT_DISTRIBUTOR_STARTUP_TIMEOUT

    monkeypatch.setenv("COINJOIN_DISTRIBUTOR_STARTUP_TIMEOUT", "1500")

    assert parse("run").distributor_startup_timeout == DEFAULT_DISTRIBUTOR_STARTUP_TIMEOUT


@pytest.mark.parametrize("value", ["0", "-1", "not-a-number"])
def test_an_unusable_distributor_startup_timeout_is_rejected(value) -> None:
    with pytest.raises(SystemExit):
        parse("run", "--distributor-startup-timeout", value)


def test_the_round_stall_timeout_defaults_to_the_engine_constant() -> None:
    from manager.engine.wasabi_engine import DEFAULT_ROUND_STALL_TIMEOUT

    assert parse("run").round_stall_timeout == DEFAULT_ROUND_STALL_TIMEOUT


def test_the_round_stall_timeout_can_be_set_or_turned_off() -> None:
    assert parse("run", "--round-stall-timeout", "7200").round_stall_timeout == 7200
    assert parse("run", "--round-stall-timeout", "0").round_stall_timeout == 0


@pytest.mark.parametrize("value", ["-1", "1.5", "not-a-number"])
def test_an_unusable_round_stall_timeout_is_rejected(value) -> None:
    with pytest.raises(SystemExit):
        parse("run", "--round-stall-timeout", value)


def test_the_joinmarket_generator_help_can_be_rendered() -> None:
    # An unescaped % in a help string makes argparse fail while formatting it.
    with pytest.raises(SystemExit) as exit_info:
        parse("genscen-joinmarket", "--help")

    assert exit_info.value.code == 0
