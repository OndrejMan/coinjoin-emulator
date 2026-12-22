import argparse
import json
import os
import re
import signal
import sys
import uuid
from traceback import print_exception
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import manager.commands.genscen
import manager.commands.genscen_joinmarket
from manager.btc_datadir_snapshot import snapshot_btc_datadir
from manager.driver import Driver
from manager.engine.engine_base import EngineBase
from manager.engine.joinmarket_engine import JoinmarketEngine
from manager.engine.wasabi_engine import (
    DEFAULT_DISTRIBUTOR_STARTUP_TIMEOUT,
    DEFAULT_ROUND_STALL_TIMEOUT,
    WasabiEngine,
)
from manager.exceptions import StartupError, StartupQuotaError
from manager.run_log import RunLog
from manager.run_timezone import DEFAULT_RUN_TIMEZONE

args: argparse.Namespace | None = None
engine: EngineBase | None = None
driver: Driver | None = None
versions = set()

def handle_shutdown_signal(signum, frame):
    """Convert SIGTERM to SystemExit to ensure the cleanup phase runs"""
    signal_name = "SIGTERM" if signum == signal.SIGTERM else "SIGINT"
    print(f"\n[manager.py] Received {signal_name}, triggering cleanup...", flush=True)
    raise SystemExit(128 + signum)

RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")
DEFAULT_BTC_DOWNLOAD_PATH = "btc-node:/home/bitcoin/data/"


def pod_images(value: str) -> dict[str, str]:
    """The pipeline fixes each versioned pod image at submission time."""
    try:
        images = json.loads(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected a JSON object of pod images") from error
    if not isinstance(images, dict) or not images or any(
        not isinstance(ref, str) or not re.fullmatch(r"[a-zA-Z0-9._:/-]+@sha256:[a-f0-9]{64}", ref)
        for ref in images.values()
    ):
        raise argparse.ArgumentTypeError("expected pod names mapped to name@sha256:<digest>")
    return images


def timezone_name(value: str) -> str:
    """Validate an IANA timezone while preserving its canonical input string."""
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise argparse.ArgumentTypeError(f"unknown IANA timezone: {value}") from error
    return value


def run_id(value: str) -> str:
    if len(value) > 63 or ".." in value or not RUN_ID_PATTERN.fullmatch(value):
        raise argparse.ArgumentTypeError(
            "run ID must be at most 63 characters, begin and end with an "
            "alphanumeric character, contain only [A-Za-z0-9._-], and must "
            "not contain '..'"
        )
    return value


def write_controller_marker(path: str, message: str = "done") -> None:
    if not path:
        return
    marker = os.path.abspath(path)
    os.makedirs(os.path.dirname(marker), exist_ok=True)
    # The uploader watches for the file. It must not read an empty marker.
    with open(marker + ".tmp", "w", encoding="utf-8") as stream:
        stream.write(message + "\n")
    os.replace(marker + ".tmp", marker)


def finalize_controller_marker(exit_code: int, *, quota_wait: bool = False) -> int:
    done_marker = getattr(args, "controller_done_marker", "")
    failed_marker = getattr(args, "controller_failed_marker", "")
    marker = done_marker if exit_code == 0 else failed_marker
    try:
        if quota_wait:
            write_controller_marker(marker, f"startup-quota-v1:{uuid.uuid4().hex}")
        else:
            write_controller_marker(marker)
    except OSError as error:
        print(f"- failed to write controller marker {marker}: {error}", file=sys.stderr, flush=True)
        if exit_code == 0:
            try:
                write_controller_marker(failed_marker)
            except OSError as failed_error:
                print(
                    f"- failed to write controller failure marker {failed_marker}: {failed_error}",
                    file=sys.stderr,
                    flush=True,
                )
        exit_code = 1
    return exit_code


def run():
    if engine is None:
        raise RuntimeError("Engine is not initialized")
    if args is None:
        raise RuntimeError("Arguments are not initialized")
    if driver is None:
        raise RuntimeError("Driver is not initialized")

    # Register signal handlers to ensure finally block runs on SIGTERM/SIGINT
    signal.signal(signal.SIGTERM, handle_shutdown_signal)
    signal.signal(signal.SIGINT, handle_shutdown_signal)

    engine.run_log = RunLog().install()
    try:
        return run_engine(engine, driver, args)
    finally:
        engine.run_log.close()
        engine.run_log = None


def run_engine(engine, driver, args):
    if getattr(args, "preallocate_pods", False):
        # Even diagnostics and cleanup can touch a namespace. Validate the scope first.
        try:
            driver.validate_preallocation()
        except (StartupError, ValueError) as error:
            print(f"Invalid pod preallocation: {error}", file=sys.stderr, flush=True)
            return finalize_controller_marker(1)

    exit_code = 0
    quota_wait = False
    try:
        engine.run()
    except StartupQuotaError as error:
        quota_wait = getattr(args, "preallocate_pods", False)
        print(f"Terminating exception: {error}", file=sys.stderr, flush=True)
        print_exception(error)
        exit_code = 1
    except KeyboardInterrupt:
        print()
        print("KeyboardInterrupt received", flush=True)
        exit_code = 130
    except SystemExit as e:
        # Re-raising here would skip the controller marker and lose the exit
        # code, so the shutdown is finished like any other failed run.
        print("[manager.py] SystemExit caught, proceeding to cleanup...", flush=True)
        exit_code = e.code if isinstance(e.code, int) and e.code > 0 else 1
    except Exception as e:
        print(f"Terminating exception: {e}", file=sys.stderr, flush=True)
        print_exception(e)
        exit_code = 1

    if quota_wait:
        # A partial startup has no rounds. In particular do not query or
        # download from gated Bitcoin/Wasabi pods that have never run.
        cleanup_step("release startup resources", lambda: driver.cleanup(args.image_prefix))
    else:
        if exit_code:
            try:
                engine.report_infrastructure_state()
            except Exception as e:  # pylint: disable=broad-exception-caught
                print(f"- could not report infrastructure state: {e}", file=sys.stderr, flush=True)
        if cleanup(engine, driver, args):
            exit_code = 1

    if quota_wait or (exit_code and getattr(args, "preallocate_pods", False) and engine.node is None):
        if engine.run_log is not None and not args.no_logs:
            cleanup_step("store startup log", lambda: store_startup_log(engine))
    return finalize_controller_marker(exit_code, quota_wait=quota_wait)


def store_startup_log(engine):
    path = engine.log_run_path()
    if os.path.exists(os.path.join(path, "coinjoin_emulator_data")):
        return
    os.makedirs(path, exist_ok=True)
    engine.run_log.copy_to(os.path.join(path, "startup.log"))


def download_btc_data(node, driver, dest_path, download_path):
    """Copy the raw Bitcoin data out before the driver removes the resources."""
    if ":" not in download_path:
        raise ValueError("download path must use '<container-or-pod>:<source-path>' format")
    name, src_path = download_path.split(":", 1)
    if not name or not src_path:
        raise ValueError("download path must include both container/pod name and source path")
    os.makedirs(dest_path, exist_ok=True)
    print(f"Downloading {download_path} to {dest_path}", flush=True)
    height = snapshot_btc_datadir(node, driver, name, src_path, dest_path)
    print(f"- {download_path} downloaded to {dest_path} at block height {height}", flush=True)


def cleanup_step(description, action):
    """Run one cleanup action; a failure must not skip the remaining ones."""
    try:
        action()
        return False
    except BaseException as e:  # pylint: disable=broad-exception-caught
        print(f"- failed to {description}: {e}", file=sys.stderr, flush=True)
        print_exception(e)
        return True


def cleanup(engine, driver, args):
    """Collect artifacts and release resources; returns True if a step failed."""
    print("[manager.py] Starting cleanup phase...", flush=True)
    failed = cleanup_step("stop coinjoins", engine.stop_coinjoins)
    failed |= cleanup_step("shut down engine resources", engine.shutdown_engine)
    if not args.no_logs:
        if engine.node is None:
            print("- skipping log storage: Bitcoin node is not initialized", flush=True)
        else:
            print("[manager.py] Storing logs...", flush=True)
            failed |= cleanup_step("store logs", engine.store_logs)
    if args.download_btc_data:
        if engine.node is None:
            print("- skipping btc data download: Bitcoin node is not initialized", flush=True)
        else:
            failed |= cleanup_step(
                "download btc data",
                lambda: download_btc_data(engine.node, driver, args.download_btc_data, args.download_path),
            )
    print("[manager.py] Cleaning up resources...", flush=True)
    failed |= cleanup_step("cleanup driver resources", lambda: driver.cleanup(args.image_prefix))
    print("[manager.py] Cleanup complete", flush=True)
    return failed


def positive_seconds(value):
    """Parse a timeout in whole seconds, rejecting zero and negatives."""
    try:
        seconds = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"timeout must be an integer number of seconds: {value!r}") from error
    if seconds <= 0:
        raise argparse.ArgumentTypeError(f"timeout must be a positive number of seconds: {value!r}")
    return seconds


def seconds_or_off(value):
    """Parse a timeout in whole seconds where zero turns the timeout off."""
    try:
        seconds = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"timeout must be an integer number of seconds: {value!r}") from error
    if seconds < 0:
        raise argparse.ArgumentTypeError(f"timeout must not be negative: {value!r}")
    return seconds


def add_run_controls(run_subparser):
    """Pod images, resource overrides and timeouts for a single run."""
    run_subparser.add_argument("--pod-images", type=pod_images, help="JSON image lock supplied by the pipeline")
    run_subparser.add_argument(
        "--pod-resources",
        help="JSON overrides by emulator pod role (cpu_request, cpu_limit, memory_request_mib, memory_limit_mib)",
    )
    run_subparser.add_argument(
        "--distributor-startup-timeout",
        type=positive_seconds,
        default=DEFAULT_DISTRIBUTOR_STARTUP_TIMEOUT,
        metavar="SECONDS",
        help=(
            "how long to wait for the distributor wallet to answer before failing the run "
            f"(default {DEFAULT_DISTRIBUTOR_STARTUP_TIMEOUT}s)"
        ),
    )
    run_subparser.add_argument(
        "--round-stall-timeout",
        type=seconds_or_off,
        default=DEFAULT_ROUND_STALL_TIMEOUT,
        metavar="SECONDS",
        help=(
            "end a Wasabi run limited only by rounds once no coinjoin has completed for this long, "
            "storing its data as after a reached limit; 0 keeps waiting "
            f"(default {DEFAULT_ROUND_STALL_TIMEOUT}s)"
        ),
    )


def build_parser():
    """Build the manager command line; kept out of __main__ so it can be tested."""
    parser = argparse.ArgumentParser(description="Run coinjoin simulation setup")
    subparsers = parser.add_subparsers(dest="command", title="command")

    parser.add_argument(
        "--engine",
        type=str,
        choices=["wasabi", "joinmarket"],
        default="wasabi",
    )
    parser.add_argument(
        "--driver",
        type=str,
        choices=["docker", "podman", "kubernetes", "openshift"],
        default="docker",
    )
    parser.add_argument("--no-logs", action="store_true", default=False)
    parser.add_argument(
        "--run-timezone",
        type=timezone_name,
        default=DEFAULT_RUN_TIMEZONE,
        metavar="IANA_ZONE",
        help=f"IANA timezone used in newly created run directory names (default: {DEFAULT_RUN_TIMEZONE}).",
    )

    parser.add_argument(
        "--in-cluster",
        action="store_true",
        default=False,
        help="Run inside Kubernetes using its service account and Service DNS (explicit opt-in)"
    )

    build_subparser = subparsers.add_parser("build", help="build images")
    build_subparser.add_argument(
        "--force-rebuild", action="store_true", help="force rebuild of images"
    )
    build_subparser.add_argument("--namespace", type=str, default="coinjoin")
    build_subparser.add_argument(
        "--image-prefix", type=str, default="", help="image prefix"
    )
    build_subparser.add_argument("--btc-node-image", type=str, default="", help="exact btc-node image")
    build_subparser.add_argument(
        "--joinmarket-client-server-image", type=str, default="", help="exact joinmarket-client-server image"
    )
    build_subparser.add_argument("--irc-server-image", type=str, default="", help="exact irc-server image")
    build_subparser.add_argument(
        "--coinjoin-infrastructure-local-build", action="store_true", default=False,
        help="build emulator infrastructure images, including versioned Wasabi images, from local sources",
    )

    run_subparser = subparsers.add_parser("run", help="run simulation")
    run_subparser.add_argument(
        "--force-rebuild", action="store_true", help="force rebuild of images"
    )
    run_subparser.add_argument(
        "--image-prefix", type=str, default="", help="image prefix"
    )
    run_subparser.add_argument("--btc-node-image", type=str, default="", help="exact btc-node image")
    run_subparser.add_argument(
        "--joinmarket-client-server-image", type=str, default="", help="exact joinmarket-client-server image"
    )
    run_subparser.add_argument("--irc-server-image", type=str, default="", help="exact irc-server image")
    run_subparser.add_argument(
        "--coinjoin-infrastructure-local-build", action="store_true", default=False,
        help="build emulator infrastructure images, including versioned Wasabi images, from local sources",
    )
    run_subparser.add_argument(
        "--scenario", type=str, help="scenario specification file"
    )
    run_subparser.add_argument(
        "--btcFolder", type=str, default="", help="host folder with existing btc-node data"
    )
    run_subparser.add_argument(
        "--btc-node-arg", action="append", default=[], help="extra bitcoind argument (repeatable)"
    )
    run_subparser.add_argument(
        "--btc-node-ip", type=str, help="override btc-node ip", default=""
    )
    run_subparser.add_argument(
        "--wasabi-backend-ip",
        type=str,
        help="override wasabi-backend ip",
        default="",
    )
    run_subparser.add_argument(
        "--control-ip", type=str, help="control ip", default="localhost"
    )
    run_subparser.add_argument(
        "--download-btc-data", type=str, default="",
        help="local directory to copy the raw Bitcoin node data into before cleanup",
    )
    run_subparser.add_argument(
        "--download-path", type=str, default=DEFAULT_BTC_DOWNLOAD_PATH,
        help="'<container-or-pod>:<source-path>' to download when --download-btc-data is set",
    )
    run_subparser.add_argument(
        "--run-id",
        type=run_id,
        default=None,
        help="Deterministic output directory name instead of the timestamp/scenario name.",
    )
    run_subparser.add_argument(
        "--controller-done-marker",
        default="",
        help="Write this marker after logs and requested Bitcoin data are stored.",
    )
    run_subparser.add_argument(
        "--controller-failed-marker",
        default="",
        help="Write this marker when the emulation or artifact collection fails.",
    )
    run_subparser.add_argument(
        "--preallocate-pods", action="store_true",
        default=os.getenv("COINJOIN_K8S_PREALLOCATE") == "1",
        help="Create all Kubernetes pods with scheduling gates before starting the first service.",
    )
    add_run_controls(run_subparser)
    run_subparser.add_argument("--proxy", type=str, default="")
    run_subparser.add_argument("--namespace", type=str, default="coinjoin")
    run_subparser.add_argument("--reuse-namespace", action="store_true", default=False)
    run_subparser.add_argument("--k8s-pull-secret", type=str, default=None, help="Path to Docker config.json for k8s imagePullSecret (or set K8S_PULL_SECRET env var)")

    clean_subparser = subparsers.add_parser("clean", help="clean up")
    clean_subparser.add_argument("--namespace", type=str, default="coinjoin")
    clean_subparser.add_argument(
        "--reuse-namespace", action="store_true", default=False
    )
    clean_subparser.add_argument("--proxy", type=str, default="")
    clean_subparser.add_argument(
        "--image-prefix", type=str, default="", help="image prefix"
    )
    clean_subparser.add_argument("--k8s-pull-secret", type=str, default=None, help="Path to Docker config.json for k8s imagePullSecret (or set K8S_PULL_SECRET env var)")

    genscen_subparser = subparsers.add_parser("genscen", help="generate scenario file")
    manager.commands.genscen.setup_parser(genscen_subparser)

    genscen_jm_subparser = subparsers.add_parser("genscen-joinmarket", help="generate JoinMarket scenario file")
    manager.commands.genscen_joinmarket.setup_parser(genscen_jm_subparser)

    return parser


if __name__ == "__main__":
    parser = build_parser()
    args = parser.parse_args()

    if getattr(args, "pod_images", None) is not None and args.driver != "kubernetes":
        parser.error("--pod-images requires Kubernetes")
    if getattr(args, "pod_resources", None) is not None and args.driver not in ("kubernetes", "openshift"):
        parser.error("--pod-resources requires Kubernetes or OpenShift")
    if getattr(args, "preallocate_pods", False) and args.driver != "kubernetes":
        print("Pod preallocation requires --driver kubernetes", file=sys.stderr, flush=True)
        sys.exit(finalize_controller_marker(1))

    if args.command == "genscen":
        manager.commands.genscen.handler(args)
        sys.exit(0)
    if args.command == "genscen-joinmarket":
        manager.commands.genscen_joinmarket.handler(args)
        sys.exit(0)

    match args.driver:
        case "docker":
            from manager.driver.docker import DockerDriver

            driver = DockerDriver(args.namespace, getattr(args, "run_id", None))
        case "podman":
            from manager.driver.podman import PodmanDriver

            driver = PodmanDriver(args.namespace, getattr(args, "run_id", None))
        case "kubernetes":
            from manager.driver.kubernetes import KubernetesDriver

            # Support for k8s image pull secret
            k8s_pull_secret = args.k8s_pull_secret or os.environ.get("K8S_PULL_SECRET")
            driver = KubernetesDriver(args.namespace,
                                      args.reuse_namespace,
                                      k8s_pull_secret,
                                      in_cluster=args.in_cluster,
                                      run_id=getattr(args, "run_id", None))
        case "openshift":
            from manager.driver.openshift import OpenshiftDriver
            k8s_pull_secret = args.k8s_pull_secret or os.environ.get("K8S_PULL_SECRET")
            driver = OpenshiftDriver(args.namespace, args.reuse_namespace, k8s_pull_secret)
        case _:
            print(f"Unknown driver '{args.driver}'")
            sys.exit(1)

    match args.engine:
        case "joinmarket":
            engine = JoinmarketEngine(args, driver)
        case "wasabi":
            engine = WasabiEngine(args, driver)
        case _:
            print(f"Unknown engine '{args.engine}'")
            sys.exit(1)

    engine.load_scenario()
    if args.command == "run" and args.pod_resources is not None:
        try:
            engine.configure_pod_resources(args.pod_resources)
        except ValueError as error:
            print(f"Invalid --pod-resources: {error}", file=sys.stderr, flush=True)
            sys.exit(finalize_controller_marker(1))

    match args.command:
        case "build":
            engine.prepare_images()
        case "clean":
            driver.cleanup(args.image_prefix)
        case "run":
            sys.exit(run())
        case _:
            print(f"Unknown command '{args.command}'")
            sys.exit(1)
