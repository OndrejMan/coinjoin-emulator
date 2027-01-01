import json
import multiprocessing
import multiprocessing.pool
import os
import random
import re
import sys
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path
from time import sleep, time
from traceback import print_exception

import requests

from manager.driver import ContainerSpec
from manager.engine.base.manifest import ProducerLabelEvidence
from manager.engine.configuration import ScenarioConfig, WalletConfig, WasabiConfig
from manager.engine.engine_base import EngineBase
from manager.engine.postmix_spends import PostmixSpendSchedule, PostmixTarget
from manager.engine.wasabi_postmix import WasabiPostmix
from manager.exceptions import PodReservationError
from manager.resources import ContainerResources
from manager.wasabi_backend_factory import (
    BackendArchitecture,
    create_backend,
    create_coordinator,
    detect_backend_architecture,
    get_backend_image_names,
    get_backend_version,
)
from manager.wasabi_backend_protocol import WasabiBackendProtocol
from manager.wasabi_clients import WasabiClient
from manager.wasabi_coordinator_protocol import WasabiCoordinatorProtocol
from manager.wasabi_versions import RPC_TARGET_VERSIONS, client_resource_role, version_at_least, version_below

SUCCESSFUL_BROADCAST_RE = re.compile(
    r"successfully\s+broadcast(?:ed)?\s+(?:the\s+)?coinjoin(?:\s+transaction)?:\s*([0-9a-f]{64})",
    re.IGNORECASE,
)
WASABI_COORDINATOR_LOG_PATH = "/home/wasabi/.walletwasabi/coordinator/Logs.txt"
WASABI_CLIENT_DATA_PATH = "/home/wasabi/.walletwasabi/client/"
ANON_SCORE_TARGET_ENV = "WASABI_ANON_SCORE_TARGET"
# Written by the run.sh of the latest images into the data each container stores.
WASABI_UPSTREAM_RECORD = "wasabi-upstream.json"
WASABI_SETTLEMENT_BLOCKS_AFTER_LIMIT = 3
DEFAULT_DISTRIBUTOR_STARTUP_TIMEOUT = 900
# Once the wallets can no longer fill the coordinator's minimum input count, every round
# aborts and a run limited by rounds alone would wait for its count forever. A run that
# recovered on its own went 65 minutes without a coinjoin, so the default stays above that.
DEFAULT_ROUND_STALL_TIMEOUT = 5400
# The round count comes from a Kubernetes exec into the coordinator, which the API server
# can refuse for several seconds (HTTP 500) while it or the kubelet recovers. Retrying at
# once turned such an outage into a failed run, so the refresh waits about a minute in all.
COUNTER_REFRESH_DELAYS_SECONDS = (2, 4, 8, 16, 30)
EARLY_END_FILE = "early_end.json"
EARLY_END_SCHEMA_VERSION = "1.0"
WASABI_BACKEND_CONFIG_PATH = "/home/wasabi/.walletwasabi/backend/WabiSabiConfig.json"
WASABI_BACKEND_CONFIG_TIMEOUT_SECONDS = 120
WASABI_COORDINATOR_START_TIMEOUT_SECONDS = 120
WASABI_COORDINATOR_START_ATTEMPTS = 3
WASABI_COORDINATOR_RETRYABLE_STARTUP_FAILURES = {
    "Bitcoin Node is not fully synchronized": "raced a freshly mined block",
    "address already in use": "could not bind port 37128",
}


def coordinator_retry_reason(coordinator_logs):
    """Explain a known transient coordinator startup failure, if present."""
    for marker, reason in WASABI_COORDINATOR_RETRYABLE_STARTUP_FAILURES.items():
        if marker in coordinator_logs:
            return reason
    return None


def successful_broadcast_txids(log_texts: Iterable[str]) -> set[str]:
    """Extract unique normalized transaction ids from Wasabi broadcast records."""
    return {match.group(1).lower() for log_text in log_texts for match in SUCCESSFUL_BROADCAST_RE.finditer(log_text)}


class RoundLog:
    """Keep only the broadcast IDs and an unfinished line between samples."""

    def __init__(self, source):
        self.source = source
        self.ids: set[str] = set()
        self.partial = b""

    def count(self) -> int:
        reset, data = self.source.read()
        if reset:
            self.partial = b""
        if data:
            chunk = self.partial + data
            self.ids.update(successful_broadcast_txids([chunk.decode("utf-8", errors="replace")]))
            self.partial = chunk.rsplit(b"\n", 1)[-1]
        return len(self.ids)


def upstream_builds(data_path: str) -> dict[str, list[str]]:
    """Group the stored containers by the WalletWasabi build their image recorded.

    Only the ``latest`` images write the record. Each image resolves ``latest`` when it
    is built, so a coordinator and its clients can come from different releases.
    """
    builds: dict[str, list[str]] = {}
    for record_path in sorted(Path(data_path).rglob(WASABI_UPSTREAM_RECORD)):
        container = record_path.relative_to(data_path).parts[0]
        try:
            record = json.loads(record_path.read_text(encoding="utf-8"))
            build = f"{record['ref']} ({record['commit']})"
        except (OSError, ValueError, KeyError, TypeError) as error:
            build = f"unreadable record ({error!r})"
        builds.setdefault(build, []).append(container)
    return builds


class WasabiEngine(EngineBase):
    # Seconds a run limited by rounds alone may go without a coinjoin; the run argument overrides it.
    round_stall_timeout: int = DEFAULT_ROUND_STALL_TIMEOUT
    # Set when the run stops before its scenario limit; stored with the run's data.
    early_end: dict[str, object] | None = None
    _round_log: RoundLog | None = None
    postmix_spends: PostmixSpendSchedule | None = None

    def __init__(self, args, driver):
        self.coordinator: WasabiCoordinatorProtocol | None = None
        self.backend: WasabiBackendProtocol | None = None
        self.backend_architecture: BackendArchitecture | None = None
        self._initial_block = 0
        self.round_ids: set[str] = set()
        self.round_stall_timeout = int(getattr(args, "round_stall_timeout", DEFAULT_ROUND_STALL_TIMEOUT))
        super().__init__(args, driver, WASABI_CLIENT_DATA_PATH)

    def default_scenario(self) -> ScenarioConfig:
        return ScenarioConfig(
            name="default",
            rounds=10,  # the number of coinjoins after which the simulation stops (0 for no limit)
            blocks=0,  # the number of mined blocks after which the simulation stops (0 for no limit)
            default_version="2.6.0",
            wallets=[
                WalletConfig(funds=[200000, 50000]),
                WalletConfig(funds=[3000000], wasabi=WasabiConfig(redcoin_isolation=True)),
                WalletConfig(funds=[1000000, 500000], delay_rounds=3),
                WalletConfig(funds=[3000000, 15000]),
                WalletConfig(funds=[1000000, 500000]),
                WalletConfig(funds=[3000000, 600000]),
            ],
        )

    def determine_backend_architecture(self) -> BackendArchitecture:
        """Determine which backend architecture to use based on scenario versions."""
        return detect_backend_architecture(self.versions)

    def architecture(self) -> BackendArchitecture:
        if self.backend_architecture is None:
            self.backend_architecture = self.determine_backend_architecture()
        return self.backend_architecture

    def runs_backend(self) -> bool:
        return self.architecture() != BackendArchitecture.COORDINATOR_ONLY

    def runs_coordinator(self) -> bool:
        """Whether a separate coordinator runs; before 2.6.0 the backend coordinates."""
        return self.architecture() != BackendArchitecture.LEGACY

    def _default_resources(self, role: str) -> ContainerResources:
        return ContainerResources.for_role(
            role, client_count=len(self.scenario.wallets), separate_coordinator=self.runs_coordinator(),
            has_backend=self.runs_backend(),
        )

    def wasabi_service_env(self) -> dict[str, str]:
        """Addresses of the node and the Wasabi services a client container needs."""
        if self.node is None:
            raise RuntimeError("Bitcoin node is not initialized")
        env = {"ADDR_BTC_NODE": self.args.btc_node_ip or self.node.internal_ip}
        if self.runs_backend():
            if self.backend is None:
                raise RuntimeError("Wasabi backend is not initialized")
            env["ADDR_WASABI_BACKEND"] = self.args.wasabi_backend_ip or self.backend.internal_ip
        if self.runs_coordinator():
            if self.coordinator is None:
                raise RuntimeError(
                    f"Wasabi coordinator is not initialized for the {self.architecture().value} architecture"
                )
            env["ADDR_WASABI_COORDINATOR"] = self.coordinator.internal_ip
        return env

    def prepare_images(self):
        print("Preparing images")
        self.prepare_image("btc-node")
        self.prepare_client_images()

        self.backend_architecture = self.determine_backend_architecture()
        for image_name in get_backend_image_names(self.backend_architecture):
            base, version = image_name.split(":")
            path = f"./containers/{base}/{version}"
            self.prepare_image(image_name, path)

    def infrastructure_names(self) -> list[str]:
        names = super().infrastructure_names()
        if self.runs_backend():
            names.append("wasabi-backend")
        if self.runs_coordinator():
            names.append("wasabi-coordinator")
        return [*names, "wasabi-client-distributor"]

    def pod_resource_roles(self) -> set[str]:
        clients = {client_resource_role(w.version or self.scenario.default_version) for w in self.scenario.wallets}
        return set(self.infrastructure_names()) | clients

    def prepare_client_images(self):
        for version in self.versions:
            name = f"wasabi-client:{version}"
            path = f"./containers/wasabi-clients/{version}"
            self.prepare_image(name, path)

    def start_engine_infrastructure(self):
        if self.runs_backend():
            self.start_wasabi_backend()
        if self.runs_coordinator():
            self.start_wasabi_coordinator()

    def engine_containers(self):
        # An in-cluster endpoint is a deterministic Service name. It does not
        # depend on an IP, readiness probe or a wallet having been funded.
        address = self.driver.service_address
        node = self.args.btc_node_ip or address("btc-node")
        env = {"ADDR_BTC_NODE": node}
        if self.runs_backend():
            yield self.backend_container(node)
            env["ADDR_WASABI_BACKEND"] = self.args.wasabi_backend_ip or address("wasabi-backend")
        if self.runs_coordinator():
            yield self.coordinator_container(node)
            env["ADDR_WASABI_COORDINATOR"] = address("wasabi-coordinator")
        yield self.distributor_container(env)
        for idx, wallet in enumerate(self.scenario.wallets):
            yield self.client_container(idx, wallet, env, report_ignored=False)

    def backend_container(self, node):
        return ContainerSpec(
            "wasabi-backend",
            self.image_ref(f"wasabi-backend:{get_backend_version(self.architecture())}"),
            ports={37127: 37127},
            env={"WASABI_BIND": "http://0.0.0.0:37127", "ADDR_BTC_NODE": node},
            resources=self.container_resources("wasabi-backend"),
        )

    def start_wasabi_backend(self):
        """Start the Wasabi backend with the appropriate version."""
        if self.node is None:
            raise RuntimeError("Bitcoin node is not initialized")
        if self.backend_architecture is None:
            self.backend_architecture = self.determine_backend_architecture()

        version = get_backend_version(self.backend_architecture)

        spec = self.backend_container(self.args.btc_node_ip or self.node.internal_ip)
        wasabi_backend_ip, wasabi_backend_ports, route = spec.start(self.driver)
        sleep(1)

        config_path = f"./containers/wasabi-backend/{version}/WabiSabiConfig.json"
        with open(config_path, "r") as config_file:
            backend_config = json.load(config_file)
        backend_config.update(self.scenario.backend or {})

        with tempfile.NamedTemporaryFile(delete=False) as tmp_file:
            scenario_file = tmp_file.name
            tmp_file.write(json.dumps(backend_config, indent=2).encode())

        self.upload_backend_config(scenario_file)

        backend_host, backend_port = self.service_endpoint(
            wasabi_backend_ip, 37127, wasabi_backend_ports, route
        )
        self.backend = create_backend(
            self.backend_architecture,
            host=backend_host,
            port=backend_port,
            internal_ip=wasabi_backend_ip,
            proxy=self.args.proxy,
        )
        self.backend.wait_ready()
        print(f"- started wasabi-backend ({self.backend_architecture.value} architecture)")

    def upload_backend_config(self, config_file):
        """Upload the config once the backend has created its data directory.

        run.sh deletes that directory and only the started backend recreates
        it, so a slow start fails the first attempts with a missing path.
        """
        deadline = time() + WASABI_BACKEND_CONFIG_TIMEOUT_SECONDS
        while True:
            try:
                self.driver.upload("wasabi-backend", config_file, WASABI_BACKEND_CONFIG_PATH)
                return
            except Exception as e:  # pylint: disable=broad-exception-caught
                if time() >= deadline:
                    print_exception(e)
                    raise
            sleep(1)

    def coordinator_container(self, node):
        return ContainerSpec(
            "wasabi-coordinator",
            self.image_ref(f"wasabi-coordinator:{get_backend_version(self.architecture())}"),
            ports={37128: 37128},
            env={"ADDR_BTC_NODE": node, "WASABI_BIND": "http://0.0.0.0:37128"},
            resources=self.container_resources("wasabi-coordinator"),
        )

    def start_wasabi_coordinator(self):
        """Start the Wasabi coordinator (split and coordinator-only architectures)."""
        if self.node is None:
            raise RuntimeError("Bitcoin node is not initialized")
        if self.backend_architecture is None:
            self.backend_architecture = self.determine_backend_architecture()
        version = get_backend_version(self.backend_architecture)
        for attempt in range(1, WASABI_COORDINATOR_START_ATTEMPTS + 1):
            spec = self.coordinator_container(self.args.btc_node_ip or self.node.internal_ip)
            wasabi_coordinator_ip, wasabi_coordinator_ports, route = spec.start(self.driver)
            self.upload_coordinator_config(version)

            coordinator_host, coordinator_port = self.service_endpoint(
                wasabi_coordinator_ip, 37128, wasabi_coordinator_ports, route
            )
            self.coordinator = create_coordinator(
                host=coordinator_host,
                port=coordinator_port,
                internal_ip=wasabi_coordinator_ip,
                proxy=self.args.proxy,
            )
            try:
                self.coordinator.wait_ready(timeout=WASABI_COORDINATOR_START_TIMEOUT_SECONDS)
            except TimeoutError as error:
                try:
                    coordinator_logs = self.driver.logs("wasabi-coordinator").strip()
                except Exception as log_error:
                    coordinator_logs = f"<unable to read coordinator logs: {log_error}>"
                retry_reason = coordinator_retry_reason(coordinator_logs)
                if attempt < WASABI_COORDINATOR_START_ATTEMPTS and retry_reason is not None:
                    print(
                        f"[WARNING] wasabi-coordinator {retry_reason} "
                        f"(attempt {attempt}/{WASABI_COORDINATOR_START_ATTEMPTS}); restarting it"
                    )
                    self.driver.stop("wasabi-coordinator")
                    continue
                raise Exception(
                    f"Wasabi coordinator failed to start: {error}\nCoordinator logs:\n{coordinator_logs}"
                ) from error
            print("- started wasabi-coordinator")
            return

    def upload_coordinator_config(self, version):
        """Upload the coordinator Config.json with the scenario backend overrides."""
        if self.node is None:
            raise RuntimeError("Bitcoin node is not initialized")
        # From v2.6.0 the coordinator reads its WabiSabi settings from Config.json (not WabiSabiConfig.json).
        # Source template is Config.json; still substitute ADDR_BTC_NODE so the RPC endpoint is valid.
        config_path = f"./containers/wasabi-coordinator/{version}/Config.json"
        with open(config_path, "r") as config_file:
            raw = config_file.read()
        raw = raw.replace(
            "${ADDR_BTC_NODE}",
            self.args.btc_node_ip or self.node.internal_ip or "btc-node",
        )
        coordinator_config = json.loads(raw)
        coordinator_config.update(self.scenario.backend or {})

        with tempfile.TemporaryDirectory() as staging_dir:
            staged_config = Path(staging_dir) / "coordinator-config.json"
            staged_config.write_text(json.dumps(coordinator_config, indent=2), encoding="utf-8")
            staged_config.chmod(0o644)
            self.driver.upload(
                "wasabi-coordinator",
                str(staged_config),
                "/home/wasabi/coordinator-config.json",
            )
            ready_file = Path(staging_dir) / "coordinator-config.ready"
            ready_file.touch()
            self.driver.upload(
                "wasabi-coordinator",
                str(ready_file),
                "/home/wasabi/coordinator-config.ready",
            )

    def distributor_container(self, env):
        distributor_version = self.scenario.distributor_version or self.scenario.default_version
        return ContainerSpec(
            "wasabi-client-distributor",
            self.image_ref(f"wasabi-client:{distributor_version}"),
            env=env,
            ports={37128: 37131},
            resources=self.container_resources("wasabi-client-distributor"),
        )

    def start_distributor(self):
        spec = self.distributor_container(self.wasabi_service_env())
        wasabi_client_distributor_ip, wasabi_client_distributor_ports, route = spec.start(self.driver)
        distributor_version = self.scenario.distributor_version or self.scenario.default_version
        distributor_host, distributor_port = self.service_endpoint(
            wasabi_client_distributor_ip, 37128, wasabi_client_distributor_ports, route
        )
        self.distributor = self.init_wasabi_client(
            distributor_version,
            distributor_host,
            port=distributor_port,
            name="wasabi-client-distributor",
            delay=(0, 0),
            stop=(0, 0),
        )
        self.distributor.send_fee_rate = self.scenario.distributor_fee_rate
        timeout = int(getattr(self.args, "distributor_startup_timeout", DEFAULT_DISTRIBUTOR_STARTUP_TIMEOUT))
        if not self.distributor.wait_wallet(timeout=timeout):
            print(f"- could not start distributor (application timeout {timeout} seconds)")
            raise Exception("Could not start distributor")
        print("- started distributor")

    def init_wasabi_client(self, version, ip, port, name, delay, stop):
        client = WasabiClient(version)(
            host=ip,
            port=port,
            name=name,
            proxy=self.args.proxy,
            version=version,
            delay=delay,
            stop=stop,
        )
        client.terminal_state = self._terminal_client_state
        return client

    def _terminal_client_state(self, name):
        state = self.container_state_text(name)
        if state in ("exited", "dead", "gone") or state.startswith(("pod phase Failed", "pod phase Succeeded")):
            return state
        if "container terminated:" in state:
            return state
        return None

    def client_container(self, idx: int, wallet: WalletConfig, service_env, *, report_ignored=True):
        def warn(message):
            if report_ignored:
                print(message)

        version = wallet.version or self.scenario.default_version

        wasabi_config = wallet.wasabi
        anon_score_target = self.scenario.wallet_target(wallet)
        redcoin_isolation = (
            wasabi_config.redcoin_isolation if wasabi_config else self.scenario.default_redcoin_isolation
        )

        if anon_score_target is not None and version_below(version, "2.0.3"):
            anon_score_target = None
            warn(
                f"Anon Score Target is ignored for wallet {idx} as it is curently supported only for version 2.0.3 and newer"
            )

        if redcoin_isolation is not None and version_below(version, "2.0.3"):
            redcoin_isolation = None
            warn(
                f"Redcoin isolation is ignored for wallet {idx} as it is curently supported only for version 2.0.3 and newer"
            )

        if version_at_least(version, "2.6.0"):
            if redcoin_isolation is not None:
                warn(f"WARNING: redcoin isolation setting ignored for wallet {idx}: {version} keeps it on")
            redcoin_isolation = None

        name = f"wasabi-client-{idx:03}"
        optional_env = {
            **service_env,
            ANON_SCORE_TARGET_ENV: str(anon_score_target) if anon_score_target else None,
            "WASABI_REDCOIN_ISOLATION": (str(redcoin_isolation) if redcoin_isolation is not None else None),
        }

        # The driver passes the environment straight to the container runtime,
        # which has no representation for an unset value.
        client_env = {key: value for key, value in optional_env.items() if value is not None}

        return ContainerSpec(
            name,
            self.image_ref(f"wasabi-client:{version}"),
            env=client_env,
            ports={37128: 37132 + idx},
            resources=self.container_resources(client_resource_role(version)),
        )

    def start_client(self, idx: int, wallet: WalletConfig | None = None):
        if wallet is None:
            raise ValueError("wallet parameter is required")
        version = wallet.version or self.scenario.default_version
        spec = self.client_container(idx, wallet, self.wasabi_service_env())
        target = spec.options["env"].get(ANON_SCORE_TARGET_ENV)
        name = spec.name
        sleep(random.random() * 3)
        if self._wallet_start_cancelled is not None and self._wallet_start_cancelled.is_set():
            return None
        try:
            ip, manager_ports, route = spec.start(self.driver)
        except Exception as e:
            if isinstance(e, PodReservationError) or self._needs_quota_readmission(e):
                raise
            print(f"- could not start {name} ({e})")
            return None

        delay = (wallet.delay_blocks or 0, wallet.delay_rounds or 0)
        stop = (wallet.stop_blocks or 0, wallet.stop_rounds or 0)
        client_host, client_port = self.service_endpoint(ip, 37128, manager_ports, route)
        client = self.init_wasabi_client(
            version,
            client_host,
            client_port,
            f"wasabi-client-{idx:03}",
            delay,
            stop,
        )
        if wallet.wasabi:
            client.send_fee_rate = wallet.wasabi.postmix_fee_rate

        start = time()
        if not client.wait_wallet(timeout=120):
            print(f"- could not start {name} (application timeout {time() - start} seconds)")
            return None
        if target is not None and version in RPC_TARGET_VERSIONS:
            actual = client.get_wallet_info(timeout=5, repeat=3).get("anonScoreTarget")
            if actual != int(target):
                raise RuntimeError(f"{name}: requested anonScoreTarget={target}, getwalletinfo returned {actual!r}")
            print(f"- {name} verified anonScoreTarget={actual} via getwalletinfo")
        print(f"- started {client.name} (wait took {time() - start} seconds)")
        return client

    def stop_client(self, idx: int):
        self.driver.stop(f"wasabi-client-{idx:03}")

    def store_engine_logs(self, data_path: str) -> ProducerLabelEvidence:
        if self.runs_backend():
            try:
                self.driver.download(
                    "wasabi-backend",
                    "/home/wasabi/.walletwasabi/backend/",
                    os.path.join(data_path, "wasabi-backend"),
                )
                print("- stored backend logs")
            except Exception:
                print("- could not store backend logs")
                return {
                    "engine": "wasabi",
                    "complete": False,
                    "reason": "could not download Wasabi backend logs",
                    "positive_rule": "transaction id appears in a successful coordinator broadcast record",
                    "sources": [],
                }

        if self.runs_coordinator():
            try:
                self.driver.download(
                    "wasabi-coordinator",
                    "/home/wasabi/.walletwasabi/coordinator/",
                    os.path.join(data_path, "wasabi-coordinator"),
                )
                print("- stored coordinator logs")
            except Exception:
                print("- could not store coordinator logs")
                if not self.runs_backend():
                    return {
                        "engine": "wasabi",
                        "complete": False,
                        "reason": "could not download Wasabi coordinator logs",
                        "positive_rule": "transaction id appears in a successful coordinator broadcast record",
                        "sources": [],
                    }

        label_root = os.path.join(
            data_path,
            "wasabi-coordinator" if self.runs_coordinator() else "wasabi-backend",
        )
        log_paths: list[str] = sorted(
            str(path) for path in Path(label_root).rglob("Logs.txt") if path.is_file()
        )
        successful_txids = successful_broadcast_txids(
            Path(path).read_text(encoding="utf-8", errors="replace") for path in log_paths
        )
        return {
            "engine": "wasabi",
            "complete": bool(log_paths),
            "reason": None if log_paths else "captured Wasabi logs contain no Logs.txt source",
            "positive_rule": "transaction id appears in a successful coordinator broadcast record",
            "positive_count": len(successful_txids),
            "sources": [os.path.relpath(path, data_path) for path in log_paths],
        }

    def review_stored_logs(self, data_path: str) -> None:
        """Warn when the stored containers did not all run the same WalletWasabi build."""
        builds = upstream_builds(data_path)
        if len(builds) < 2:
            return
        print("[WARNING] Wasabi containers ran different upstream builds:")
        for build, containers in sorted(builds.items()):
            others = f" and {len(containers) - 1} more" if len(containers) > 1 else ""
            print(f"- {build}: {containers[0]}{others}")

    def client_gone_message(self, client, error):
        state = None
        try:
            state = self.driver.container_state(client.name)
        except Exception:  # pylint: disable=broad-exception-caught
            state = None
        where = f"container state: {state}" if state else "container state unknown"
        return (
            f"client {client.name} is unreachable at {client.host}:{client.port} "
            f"({where}). A Wasabi client that hits a fatal error exits 0 and looks "
            f"\"Completed\", so check that client's own log for the last exception "
            f"before it stopped. Underlying error: {error}"
        )

    def start_coinjoin(self, client):
        sleep(random.random() / 10)
        try:
            client.start_coinjoin()
        except requests.exceptions.ConnectionError as error:
            raise RuntimeError(self.client_gone_message(client, error)) from error

    def stop_coinjoin(self, client):
        sleep(random.random() / 10)
        try:
            client.stop_coinjoin()
        except requests.exceptions.ConnectionError as error:
            raise RuntimeError(self.client_gone_message(client, error)) from error

    def _run_limit_reached(self) -> bool:
        """Return whether the refreshed round or block count reached its scenario limit."""
        return (
            self.scenario.rounds > 0 and self.current_round >= self.scenario.rounds
        ) or (
            self.scenario.blocks > 0 and self.current_block >= self.scenario.blocks
        )

    def _refresh_progress(self) -> None:
        if self.node is None:
            raise RuntimeError("Bitcoin node is not initialized")
        self.current_round = self._refresh_counter("round", self._get_current_round)
        self.current_block = self._refresh_counter("block", self.node.get_block_count) - self._initial_block

    def _postmix_position(self) -> tuple[int, int] | None:
        """A stop, settled snapshot or payment may be much later than the start of this poll."""
        self._refresh_progress()
        if self._run_limit_reached():
            if self.postmix_spends is not None:
                self.postmix_spends.finish_targets()
            return None
        return self.current_block, self.current_round

    def prepare_wallet_schedules(self, wallets: list[WalletConfig]):
        self.postmix_spends = PostmixSpendSchedule(self.clients, wallets, "wasabi")
        for index, wallet in enumerate(wallets):
            cfg = wallet.wasabi
            self.clients[index].postmix_position = None
            if cfg and cfg.postmix_max_wait_rounds is not None:
                score = self.scenario.wallet_target(wallet)
                if not isinstance(score, int):
                    raise ValueError("Missing postmix anonymity target")
                self.postmix_spends.targets[index] = PostmixTarget(
                    score, wallet.delay_rounds or 0, cfg.postmix_max_wait_rounds,
                    100 if cfg.postmix_target_percent is None else cfg.postmix_target_percent,
                )
                self.clients[index].postmix_position = self._postmix_position

    def update_postmix_spends(self):
        if self.postmix_spends is None:
            return
        if self.node is None:
            raise RuntimeError("Bitcoin node is not initialized")
        if self._run_limit_reached():
            self.postmix_spends.finish_targets()
        elif self.postmix_spends.targets:
            postmix = WasabiPostmix(
                self.postmix_spends, self.node, self.scenario, self.current_block, self.current_round, self._postmix_position
            )
            postmix.update_targets(self.clients)
        self.postmix_spends.update(
            self.node, self.current_block, self.current_round,
            at_limit=self._run_limit_reached(), position=self._postmix_position,
        )

    def store_engine_data(self, data_path: str):
        if self.postmix_spends is not None:
            self.postmix_spends.store(data_path)
        if self.early_end is not None:
            with open(os.path.join(data_path, EARLY_END_FILE), "w", encoding="utf-8") as stream:
                json.dump(self.early_end, stream, indent=2)
                stream.write("\n")
            print("- stored early end record")

    def shutdown_engine(self):
        if self._round_log is not None:
            self._round_log.source.close()
            self._round_log = None

    def _round_stall_timeout(self) -> int:
        """Seconds without a new coinjoin after which the run ends early; 0 leaves the guard off.

        Blocks keep being mined while rounds abort, so a block limit ends the run by
        itself. Only a run limited by rounds alone can wait forever.
        """
        if self.scenario.rounds <= 0 or self.scenario.blocks > 0:
            return 0
        return self.round_stall_timeout

    @staticmethod
    def _refresh_counter(counter: str, read: Callable[[], int]) -> int:
        """Read the run's round or block count, waiting between attempts so a short outage passes."""
        attempts = len(COUNTER_REFRESH_DELAYS_SECONDS) + 1
        last_error: Exception | None = None
        for attempt, delay in enumerate((0, *COUNTER_REFRESH_DELAYS_SECONDS), start=1):
            if delay:
                sleep(delay)
            try:
                return read()
            except Exception as error:  # pylint: disable=broad-exception-caught
                last_error = error
                print(f"- could not get {counter}s".ljust(60), end="\r")
                print(f"{counter.capitalize()} exception (attempt {attempt} of {attempts}): {error}", file=sys.stderr)
        raise RuntimeError(f"Could not refresh Wasabi {counter} count after {attempts} attempts") from last_error

    def _round_stall_record(self, waited: float, timeout: int) -> dict[str, object]:
        """What the run's data keeps about a run that ended because its rounds stopped completing."""
        return {
            "schema_version": EARLY_END_SCHEMA_VERSION,
            "reason": "round_stall",
            "rounds_completed": self.current_round,
            "rounds_planned": self.scenario.rounds,
            "block": self.current_block,
            "seconds_without_round": int(waited),
            "round_stall_timeout": timeout,
        }

    def update_coinjoins(self):
        def start_condition(client):
            if self._run_limit_reached():
                return False
            if client.stop[0] > 0 and self.current_block >= client.stop[0]:
                return False
            if client.stop[1] > 0 and self.current_round >= client.stop[1]:
                return False
            if self.current_block < client.delay[0]:
                return False
            if self.current_round < client.delay[1]:
                return False
            return True

        start, stop = [], []
        for index, client in enumerate(self.clients):
            target = self.postmix_spends.targets.get(index) if self.postmix_spends else None
            if target and target.status == "settling":
                # The stop was already requested before dispatching payments.
                continue
            if start_condition(client) and (target is None or target.status == "waiting"):
                start.append(client)
            else:
                stop.append(client)

        with multiprocessing.pool.ThreadPool() as pool:
            pool.starmap(self.start_coinjoin, ((client,) for client in start))

        with multiprocessing.pool.ThreadPool() as pool:
            pool.starmap(self.stop_coinjoin, ((client,) for client in stop))

    def run_engine(self):
        print("Running simulation")
        if self.node is None:
            raise RuntimeError("Bitcoin node is not initialized")
        self._initial_block = self.node.get_block_count()
        stall_timeout = self._round_stall_timeout()
        last_round, last_progress = self.current_round, time()
        early_end: dict[str, object] | None = None
        while not self._run_limit_reached():
            self._refresh_progress()

            if self.current_round != last_round:
                last_round, last_progress = self.current_round, time()
            elif stall_timeout and (waited := time() - last_progress) >= stall_timeout:
                early_end = self.early_end = self._round_stall_record(waited, stall_timeout)
                if self.postmix_spends is not None:
                    self.postmix_spends.finish_targets()
                break

            self.update_invoice_payments()
            self.update_postmix_spends()
            self.update_coinjoins()
            print(
                f"- coinjoin rounds: {self.current_round} (block {self.current_block})".ljust(60),
                end="\r",
            )
            sleep(1)
        print()
        if early_end is None:
            print("- limit reached")
        else:
            print(
                f"- no coinjoin completed for {early_end['seconds_without_round']} seconds: "
                f"ending early at round {self.current_round} of {self.scenario.rounds}"
            )
        self.mine_settlement_blocks()

    def mine_settlement_blocks(self):
        """Mine the confirmations the last broadcast needs before artifacts are captured."""
        if self.node is None:
            raise RuntimeError("Bitcoin node is not initialized")
        print(f"- mining {WASABI_SETTLEMENT_BLOCKS_AFTER_LIMIT} settlement blocks")
        if not self.node.mine_block(WASABI_SETTLEMENT_BLOCKS_AFTER_LIMIT):
            raise RuntimeError(
                f"Bitcoin node did not mine {WASABI_SETTLEMENT_BLOCKS_AFTER_LIMIT} settlement blocks"
            )

    def _get_current_round(self) -> int:
        if self.runs_coordinator():
            follow = getattr(self.driver, "follow_file", None)
            if follow is not None:
                if self._round_log is None:
                    self._round_log = RoundLog(follow("wasabi-coordinator", WASABI_COORDINATOR_LOG_PATH))
                return self._round_log.count()
            return len(
                successful_broadcast_txids([self.driver.peek("wasabi-coordinator", WASABI_COORDINATOR_LOG_PATH)])
            )

        else:
            # In legacy versions, rounds are tracked by the backend
            return sum(
                1
                for _ in self.driver.peek(
                    "wasabi-backend",
                    "/home/wasabi/.walletwasabi/backend/WabiSabi/CoinJoinIdStore.txt",
                ).split("\n")[:-1]
            )
