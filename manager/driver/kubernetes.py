import base64
import hashlib
import os
import re
import shlex
import tarfile
import tempfile
import time
import traceback
import uuid
from functools import cached_property
from io import BytesIO
from threading import RLock
from time import sleep

import backoff
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from kubernetes.stream import stream

from manager.exceptions import KubernetesResourceQuotaError, PodReservationError, StartupError
from manager.resources import ContainerResources

from . import RESERVED_PORT_RANGE, RESERVED_PORTS_SYSCTL, ContainerSpec, Driver
from .kubernetes_file import READ_APPENDS, PodFile
from .kubernetes_requests import create_reserved

START_GATE = "coinjoin.io/await-start"
GATE_TIMEOUT_SECONDS = 30
GATE_REQUEST_SECONDS = 10
POD_IP_WAIT_TIMEOUT_SECONDS = int(os.environ.get("COINJOIN_K8S_POD_IP_TIMEOUT", "1800"))
DOWNLOAD_TIMEOUT_SECONDS = int(os.environ.get("COINJOIN_K8S_DOWNLOAD_TIMEOUT", "1800"))
UPLOAD_TIMEOUT_SECONDS = int(os.environ.get("COINJOIN_K8S_UPLOAD_TIMEOUT", "120"))
STOP_WAIT_TIMEOUT_SECONDS = int(os.environ.get("COINJOIN_K8S_STOP_TIMEOUT", "120"))
MAX_POD_POLL_SECONDS = 10
UPLOAD_COMMAND_CHUNK_SIZE = 16 * 1024
BENIGN_TAR_WARNING_RE = re.compile(
    r"^tar: .*: (file changed as we read it|socket ignored)$"
    r"|^tar: Removing leading [`'\"]?/[`'\"]? from (member names|hard link targets)$"
)


def _check_tar_stderr(name, src_path, stderr):
    for raw_line in stderr.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if not BENIGN_TAR_WARNING_RE.fullmatch(line):
            raise RuntimeError(f"download of {name}:{src_path} failed: {line}")
        print(f"[WARNING] {name}:{src_path}: {line}")


class _Base64Spool:
    """Decode a base64 stream that arrives in arbitrary text chunks into a binary file."""

    def __init__(self, target, name, src_path):
        self._target = target
        self._pending = ""
        self._written = 0
        self._invalid = None
        self._source = f"{name}:{src_path}"

    def feed(self, chunk):
        if self._invalid is not None:
            return
        self._pending += "".join(chunk.split())
        # Base64 decodes in 4-character groups; carry a partial group to the next chunk.
        usable = len(self._pending) - len(self._pending) % 4
        self._decode(self._pending[:usable])
        self._pending = self._pending[usable:]

    def finish(self):
        """Raise for invalid or empty output; call after the transfer's stderr was checked."""
        if self._invalid is None and self._pending:
            self._decode(self._pending)
            self._pending = ""
        if self._invalid is not None:
            raise RuntimeError(f"download of {self._source} returned invalid base64") from self._invalid
        if not self._written:
            raise RuntimeError(f"download of {self._source} produced an empty archive")

    def _decode(self, encoded):
        if not encoded:
            return
        try:
            payload = base64.b64decode(encoded, validate=True)
        except ValueError as error:
            self._invalid = error
            return
        self._target.write(payload)
        self._written += len(payload)


MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
MANAGED_BY_VALUE = "coinjoin-emulator"
RUN_ID_LABEL = "coinjoin.run-id"
# Who launched the run; the S3 emulation Job passes it as COINJOIN_RUN_OWNER, so a
# namespace shared by several people shows whose pods these are.
OWNER_LABEL = "coinjoin.owner"
OWNER_ENV = "COINJOIN_RUN_OWNER"
LABEL_VALUE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,61}[A-Za-z0-9])?")
MAX_RESOURCE_NAME_LENGTH = 63
RUN_SUFFIX_LENGTH = 16


def _gate_timeout(deadline):
    """Leave time for a confirming read if the PATCH response is lost."""
    remaining = min(GATE_REQUEST_SECONDS, deadline - time.monotonic())
    if remaining <= 0:
        raise PodReservationError("Scheduling gate deadline expired")
    return remaining / 3, 2 * remaining / 3


def _strip_reserved_ports_sysctl(pod_manifest):
    """Remove the reserved-port sysctl when the API server does not allow it."""
    spec = pod_manifest.get("spec") or {}
    security_context = spec.get("securityContext") or {}
    sysctls = security_context.get("sysctls") or []
    remaining = [sysctl for sysctl in sysctls if sysctl.get("name") != RESERVED_PORTS_SYSCTL]
    if len(remaining) == len(sysctls):
        return False
    if remaining:
        security_context["sysctls"] = remaining
    else:
        spec.pop("securityContext", None)
    return True


def _is_sysctl_rejection(error):
    return getattr(error, "status", None) in {400, 403, 422} and "sysctl" in str(
        getattr(error, "body", "") or error
    ).lower()


def _host_path_volumes(volumes):
    volume_mounts = []
    pod_volumes = []
    for index, (host_path, mount) in enumerate((volumes or {}).items()):
        volume_name = f"host-volume-{index}"
        volume_mounts.append({
            "name": volume_name,
            "mountPath": mount["bind"],
            "readOnly": mount.get("mode") == "ro",
        })
        pod_volumes.append({
            "name": volume_name,
            "hostPath": {"path": host_path, "type": "DirectoryOrCreate"},
        })
    return volume_mounts, pod_volumes


def _format_pod_status(status):
    phase = getattr(status, "phase", None)
    if phase is None:
        return None
    details = [f"pod phase {phase}"]
    details += [str(value) for value in (getattr(status, "reason", None), getattr(status, "message", None)) if value]
    # A Pending pod's only explanation is its scheduling condition, and an
    # exited container's reason and exit code are what tell OOMKilled from a crash.
    for condition in getattr(status, "conditions", None) or []:
        if condition.type == "PodScheduled" and condition.status == "False":
            details.append(f"unschedulable: {condition.reason}: {condition.message}")
    for container in getattr(status, "container_statuses", None) or []:
        state = getattr(container, "state", None)
        waiting = getattr(state, "waiting", None)
        terminated = getattr(state, "terminated", None)
        if waiting is not None:
            details.append(f"container waiting: {waiting.reason}: {waiting.message}")
        elif terminated is not None:
            details.append(f"container terminated: {terminated.reason} (exit code {terminated.exit_code})")
    return "; ".join(details)


class KubernetesDriver(Driver):
    _prepared: dict[str, tuple[ContainerSpec, dict, int]] | None = None
    _preallocation_uid: str | None = None

    def __init__(self, namespace="coinjoin", reuse_namespace=False, pull_secret_path=None, in_cluster=False,
                 run_id=None):

        if in_cluster:
            try:
                config.load_incluster_config()
            except Exception:
                config.load_kube_config()
        else:
            config.load_kube_config()

        self.client = client.CoreV1Api()
        # stream() swaps ``ApiClient.request`` for a websocket call while it
        # opens the exec connection. On a shared ApiClient that swap also
        # catches every plain API call another thread makes at that moment
        # (``read_namespaced_pod_status`` in a parallel download, say), so
        # exec gets its own client and the swap cannot reach anything else.
        self._exec_client = client.CoreV1Api(client.ApiClient())
        self._exec_lock = RLock()
        self._namespace = namespace
        self.reuse_namespace = reuse_namespace
        self.pull_secret_path = pull_secret_path
        self.in_cluster = in_cluster
        self.run_id = run_id
        self._service_aliases = {}
        self._pod_uids: dict[str, str] = {}
        self._service_uids: dict[str, str] = {}

    def _create_image_pull_secret(self):
        secret_name = "regcred"
        try:
            with open(self.pull_secret_path, "r") as f:
                dockerconfigjson = f.read()
            dockerconfigjson_b64 = base64.b64encode(dockerconfigjson.encode("utf-8")).decode("utf-8")

            secret = client.V1Secret(
                metadata=client.V1ObjectMeta(name=secret_name),
                data={
                    ".dockerconfigjson": dockerconfigjson_b64
                },
                type="kubernetes.io/dockerconfigjson",
            )
            # Try to create, if exists, replace
            try:
                self.client.create_namespaced_secret(namespace=self._namespace, body=secret)
                print(f"Created image pull secret {secret_name}")
            except ApiException as e:
                if e.status == 409:  # Already exists
                    self.client.replace_namespaced_secret(secret_name, self._namespace, secret)
                    print(f"Replaced image pull secret {secret_name}")
                else:
                    raise
        except Exception as e:
            print(f"Failed to create image pull secret: {e}")

    def create_namespace(self):
        namespace_manifest = {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {"name": self._namespace},
        }
        self.client.create_namespace(body=namespace_manifest)

        @backoff.on_exception(backoff.constant, Exception, interval=5, max_time=30)
        def wait_for_active():
            ns = self.client.read_namespace(self._namespace)
            if ns.status.phase != "Active":
                print(f"Namespace '{self._namespace}' is not Active yet.")
                raise Exception(f"Namespace '{self._namespace}' not Active yet.")
            print(f"Namespace '{self._namespace}' is Active.")

        wait_for_active()

    @cached_property
    def namespace(self):
        if not self.reuse_namespace:
            self.create_namespace()
            if self.pull_secret_path:
                self._create_image_pull_secret()
        return self._namespace

    def has_image(self, name):
        return True

    def build(self, name, path, build_args=None):
        pass

    def pull(self, name):
        pass

    def resource_labels(self, name):
        """Label every resource so cleanup can find exactly this emulator's own."""
        labels = {"app": name, MANAGED_BY_LABEL: MANAGED_BY_VALUE}
        if self.run_id:
            labels[RUN_ID_LABEL] = self.run_id
        owner = os.environ.get(OWNER_ENV, "").strip()
        if owner:
            if not LABEL_VALUE.fullmatch(owner):
                raise ValueError(f"{OWNER_ENV} must be a Kubernetes label value, got {owner!r}")
            labels[OWNER_LABEL] = owner
        return labels

    def owner_reference(self):
        if not self.in_cluster:
            return None
        name = os.environ.get("COINJOIN_OWNER_POD_NAME")
        uid = os.environ.get("COINJOIN_OWNER_POD_UID")
        namespace = os.environ.get("COINJOIN_OWNER_POD_NAMESPACE")
        if not any((name, uid, namespace)):
            return None
        if not all((name, uid, namespace)) or namespace != self._namespace:
            raise ValueError(
                "controller pod ownership requires a complete identity in the emulator namespace"
            )
        return {"apiVersion": "v1", "kind": "Pod", "name": name, "uid": uid}

    def resource_name(self, name):
        """The pod and Service name of the emulator's ``name``.

        In a shared namespace a run ID suffix keeps runs that start at the same
        time from creating, reading or deleting each other's pods.
        """
        if not (self.reuse_namespace and self.run_id):
            return name
        suffix = hashlib.sha256(self.run_id.encode("utf-8")).hexdigest()[:RUN_SUFFIX_LENGTH]
        return f"{name[:MAX_RESOURCE_NAME_LENGTH - RUN_SUFFIX_LENGTH - 1]}-{suffix}"

    def service_selector(self, name):
        """Select only this run's pod, since another run's pod has the same app label."""
        selector = {"app": name}
        if self.run_id:
            selector[RUN_ID_LABEL] = self.run_id
        return selector

    def resource_metadata(self, name):
        metadata = {"name": self.resource_name(name), "labels": self.resource_labels(name)}
        owner = self.owner_reference()
        if owner:
            metadata["ownerReferences"] = [owner]
        return metadata

    def cleanup_selector(self):
        """Select this run's own resources, or every managed one when no run ID is set."""
        selector = f"{MANAGED_BY_LABEL}={MANAGED_BY_VALUE}"
        if self.run_id:
            selector += f",{RUN_ID_LABEL}={self.run_id}"
        if self._preallocation_uid and (owner := os.environ.get(OWNER_ENV, "").strip()):
            selector += f",{OWNER_LABEL}={owner}"
        return selector

    def build_pod_manifest(self, name, image, env, ports, resources: ContainerResources,
                           user_id=None, volumes=None, command=None, group_id=None):
        if ports is None:
            ports = {}
        if env is None:
            env = {}

        volume_mounts, pod_volumes = _host_path_volumes(volumes)

        security_context = {
                            "allowPrivilegeEscalation": False,
                            "capabilities": {"drop": ["ALL"]},
                            "runAsNonRoot": True,
                            "seccompProfile": {"type": "RuntimeDefault"},
                        } if user_id is None else {
                            "allowPrivilegeEscalation": False,
                            "capabilities": {"drop": ["ALL"]},
                            "runAsNonRoot": True,
                            "seccompProfile": {"type": "RuntimeDefault"},
                            "runAsUser": user_id,
                            "runAsGroup": user_id if group_id is None else group_id,
                        }

        aliases = (
            [{"ip": ip, "hostnames": [service]} for service, ip in self._service_aliases.items()]
            if self.resource_name(name) != name
            else []
        )
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": self.resource_metadata(name),
            "spec": {
                "restartPolicy": "Never",
                **({"hostAliases": aliases} if aliases else {}),
                "containers": [
                    {
                        "image": image,
                        "imagePullPolicy": os.environ.get("KUBERNETES_IMAGE_PULL_POLICY", "Always"),
                        "name": self.resource_name(name),
                        "ports": [
                            {"containerPort": container_port}
                            for container_port in ports.keys()
                        ],
                        "env": [
                            {"name": k, "value": v}
                            for k, v in env.items()
                        ],
                        "volumeMounts": volume_mounts,
                        "securityContext": security_context,
                        "resources": {
                            "limits": {
                                "cpu": resources.cpu_limit,
                                "memory": f"{resources.memory_limit_mib}Mi",
                            },
                            "requests": {
                                "cpu": resources.cpu_request,
                                "memory": f"{resources.memory_request_mib}Mi",
                            },
                        },
                        # Keep the image ENTRYPOINT unless the caller overrides it
                        **({"command": command} if command is not None else {}),
                    }
                ],
                "volumes": pod_volumes,
                "securityContext": {
                    "sysctls": [{"name": RESERVED_PORTS_SYSCTL, "value": RESERVED_PORT_RANGE}]
                },
                # Add imagePullSecrets if pull_secret_path is set
                **({"imagePullSecrets": [{"name": "regcred"}]} if self.pull_secret_path else {}),
            },
        }

    def service_address(self, name):
        return f"{self.resource_name(name)}.{self.namespace}.svc.cluster.local"

    def validate_preallocation(self):
        owner = self.owner_reference()
        if not (self.reuse_namespace and self.run_id and owner):
            raise StartupError("Pod preallocation requires a run-scoped in-cluster controller")
        self._preallocation_uid = owner["uid"]

    def preallocate(self, containers: list[ContainerSpec]) -> None:
        """Create the real pods under quota, without scheduling any component.

        The manager owns cleanup, including partial batches. Never release a
        gate before *all* creates succeeded. No placeholder pod or swap.
        """
        self.validate_preallocation()
        if self._prepared is not None or len({c.name for c in containers}) != len(containers):
            raise StartupError("Duplicate pod reservation")
        self._prepared = {}
        for spec in containers:
            self._reserve(spec)
        print(f"[quota] Prepared all {len(containers)} gated emulator pods", flush=True)

    def _reserve(self, spec):
        assert self._prepared is not None
        manifest = self._manifest(spec)
        manifest["spec"]["schedulingGates"] = [{"name": START_GATE}]
        pod = self._create_pod(self.resource_name(spec.name), manifest)
        gates = [g.name for g in (pod.spec.scheduling_gates or [])]
        if START_GATE not in gates:
            raise StartupError(f"Kubernetes did not retain the scheduling gate for {spec.name}")
        self._prepared[spec.name] = (spec, manifest, gates.index(START_GATE))
        self._create_service(spec.name, spec.options["ports"])

    def _manifest(self, spec):
        opts = spec.options
        return self.build_pod_manifest(
            spec.name, spec.image, opts.get("env"), opts.get("ports"), spec.resources,
            opts.get("run_as_user"), opts.get("volumes"), opts.get("command"), opts.get("run_as_group"),
        )

    def _release(self, name, image, env, ports, resources, run_as_user, kwargs):
        assert self._prepared is not None
        spec, manifest, index = self._prepared[name]
        expected = spec.options
        actual = dict(kwargs, env=env, ports=ports, run_as_user=run_as_user)
        if image != spec.image or resources != spec.resources or any(
            actual.get(k) != expected.get(k) for k in actual.keys() | expected.keys()
        ):
            raise PodReservationError(f"Launch definition differs from the reserved pod {name}")
        self._release_gate(name, self._pod_uids[self.resource_name(name)], index)
        del self._prepared[name]
        return manifest

    def _release_gate(self, name, uid, index):
        deadline = time.monotonic() + GATE_TIMEOUT_SECONDS
        for attempt in range(2):
            try:
                self._open_gate(name, uid, index, deadline)
                return
            except PodReservationError:
                raise
            except Exception as error:
                status = (error.status or 0) if isinstance(error, ApiException) else 0
                if attempt == 0 and status in (409, 422):
                    # A different controller can remove an earlier gate.
                    current = self._gate_index(name, uid, deadline)
                    if current is not None and current != index:
                        index = current
                        continue
                elif not 400 <= status < 500 and self._gate_index(name, uid, deadline) is None:
                    # A lost response can still mean the PATCH succeeded.
                    return
                raise PodReservationError(f"Could not release reserved pod {name}: {error}") from error

    def _gate_index(self, name, uid, deadline):
        try:
            pod = self.client.read_namespaced_pod(
                name=self.resource_name(name), namespace=self.namespace, _request_timeout=_gate_timeout(deadline),
            )
        except Exception as error:
            raise PodReservationError(f"Could not confirm release of {name}: {error}") from error
        if pod.metadata.uid != uid:
            raise PodReservationError(f"Reserved pod {name} was replaced")
        return next((i for i, gate in enumerate(pod.spec.scheduling_gates or []) if gate.name == START_GATE), None)

    def _open_gate(self, name, uid, index, deadline):
        # A concurrent deletion/replacement must never open somebody else's gate.
        path = f"/spec/schedulingGates/{index}"
        self.client.patch_namespaced_pod(
            name=self.resource_name(name), namespace=self.namespace,
            _request_timeout=_gate_timeout(deadline),
            body=[
                {"op": "test", "path": "/metadata/uid", "value": uid},
                {"op": "test", "path": path + "/name", "value": START_GATE},
                {"op": "remove", "path": path},
            ],
        )

    def run(
        self,
        name,
        image,
        env=None,
        ports=None,
        *,
        resources: ContainerResources,
        run_as_user=None,
        **kwargs
    ):
        resource = self.resource_name(name)
        prepared = self._prepared is not None and name in self._prepared
        if prepared:
            pod_manifest = self._release(name, image, env, ports, resources, run_as_user, kwargs)
        else:
            pod_manifest = self.build_pod_manifest(
                name, image, env, ports, resources, run_as_user,
                kwargs.get("volumes"), kwargs.get("command"), kwargs.get("run_as_group"),
            )
            self._create_pod(resource, pod_manifest)

        try:
            pod_ip = self._wait_for_pod_ip(resource)
        except StartupError as error:
            if "SysctlForbidden" not in str(error) or not _strip_reserved_ports_sysctl(pod_manifest):
                raise
            print(f"[WARNING] kubelet forbade {RESERVED_PORTS_SYSCTL} for pod {resource}; recreating it without it")
            if self._prepared is not None:
                # Other reserved pods already have this Service IP in hostAliases.
                self._delete_reserved(resource, pod_only=True)
                pod_manifest["spec"].pop("schedulingGates", None)
            else:
                self._delete(resource)
            self._create_pod(resource, pod_manifest)
            pod_ip = self._wait_for_pod_ip(resource)
        except Exception as e:
            print(f"Failed to get pod IP: {e}")
            raise

        service = None if prepared else self._create_service(name, ports)
        if self.in_cluster:
            return self.service_address(name), dict(ports), None
        port_mapping = {x.target_port: x.node_port for x in service.spec.ports}
        return pod_ip or "", port_mapping, None

    def _create(self, create, manifest):
        if self._prepared is not None:
            return create_reserved(create, body=manifest, namespace=self.namespace)
        return create(body=manifest, namespace=self.namespace)

    def _create_service(self, name, ports):
        service_manifest = {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": self.resource_metadata(name),
            "spec": {
                "type": "NodePort",
                "selector": self.service_selector(name),
                "ports": [
                    {
                        "name": f"{name}-{container_port}",
                        "protocol": "TCP",
                        "port": container_port,
                        "targetPort": target_port,
                    }
                    for (target_port, container_port) in ports.items()
                ],
            },
        }
        try:
            resp = self._create(self.client.create_namespaced_service, service_manifest)
        except ApiException as error:
            self._check_quota(error, "service", self.resource_name(name))
            raise
        if self._prepared is not None:
            if not resp.metadata.uid:
                raise PodReservationError(f"Missing UID for Service {name}")
            self._service_uids[self.resource_name(name)] = resp.metadata.uid
        if self.resource_name(name) != name and resp.spec.cluster_ip:
            self._service_aliases[name] = resp.spec.cluster_ip
        return resp

    def _check_quota(self, error, kind, name):
        details = str(getattr(error, "body", "") or error)
        if error.status == 403 and "exceeded quota" in details.lower():
            raise KubernetesResourceQuotaError(
                f"Kubernetes quota rejected {kind} {name} in namespace {self.namespace}: {details}"
            ) from error

    def _create_pod(self, name, pod_manifest):
        for attempt in range(2):
            try:
                pod = self._create(self.client.create_namespaced_pod, pod_manifest)
                break
            except ApiException as error:
                self._check_quota(error, "pod", name)
                if attempt == 1 or not _is_sysctl_rejection(error):
                    raise
                if not _strip_reserved_ports_sysctl(pod_manifest):
                    raise
                print(f"[WARNING] API server rejected {RESERVED_PORTS_SYSCTL} for pod {name}; starting it without it")
        if self._prepared is not None:
            if not pod.metadata.uid:
                raise PodReservationError(f"Missing UID for pod {name}")
            self._pod_uids[name] = pod.metadata.uid
        return pod

    def _wait_for_pod_ip(self, name):
        """Wait for a scheduled pod's IP, giving up on a terminal pod or a deadline."""
        deadline = time.monotonic() + POD_IP_WAIT_TIMEOUT_SECONDS
        while True:
            pod = self.client.read_namespaced_pod_status(name=name, namespace=self.namespace)
            if self._prepared is not None and pod.metadata.uid != self._pod_uids[name]:
                raise PodReservationError(f"Reserved pod {name} was replaced while waiting for its IP")
            status = pod.status
            if status.pod_ip:
                return status.pod_ip
            if status.phase in {"Failed", "Succeeded"}:
                detail = " ".join(
                    str(value) for value in (status.reason, status.message) if value
                )
                raise StartupError(
                    f"Pod {name} entered terminal phase {status.phase} before receiving an IP"
                    + (f": {detail}" if detail else "")
                )
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Pod {name} did not receive an IP within {POD_IP_WAIT_TIMEOUT_SECONDS}s "
                    f"(last phase: {status.phase})"
                )
            sleep(1)

    def stop(self, name):
        resource = self.resource_name(name)
        if self._prepared is None:
            self._delete(resource)
            return
        self._delete_reserved(resource)
        self._prepared.pop(name, None)
        self._service_aliases.pop(name, None)

    def _delete(self, name):
        """Delete the pod and service and return once the name can be reused.

        A DELETE only starts the pod's termination; creating the same name
        again before it has gone answers 409 AlreadyExists. Each resource is
        deleted on its own: a pod that already vanished (evicted, deleted)
        must not leave its service behind.
        """
        for delete in (
            lambda: self.client.delete_namespaced_pod(name=name, namespace=self.namespace),
            lambda: self.client.delete_namespaced_service(name, namespace=self.namespace),
        ):
            try:
                delete()
            except Exception:
                pass
        self._wait_until_gone(name)

    def _delete_by_uid(self, delete, name, uid):
        try:
            delete(name=name, namespace=self.namespace, body={"preconditions": {"uid": uid}})
        except ApiException as error:
            if error.status != 404:
                raise

    def _delete_reserved(self, name, *, pod_only=False):
        try:
            self._delete_by_uid(self.client.delete_namespaced_pod, name, self._pod_uids[name])
            if not pod_only:
                self._delete_by_uid(self.client.delete_namespaced_service, name, self._service_uids[name])
            self._wait_until_gone(name, pod_only=pod_only)
        except Exception as error:
            raise PodReservationError(f"Could not remove reservation for {name}: {error}") from error

    def _wait_until_gone(self, name, *, pod_only=False):
        deadline = time.monotonic() + STOP_WAIT_TIMEOUT_SECONDS
        delay = 1
        while (remaining := deadline - time.monotonic()) > 0:
            if not self._exists(self.client.read_namespaced_pod, name) and (
                pod_only or not self._exists(self.client.read_namespaced_service, name)
            ):
                return
            sleep(min(delay, remaining))
            delay = min(delay * 2, MAX_POD_POLL_SECONDS)
        if self._prepared is not None:
            raise TimeoutError(f"{name} is still terminating after {STOP_WAIT_TIMEOUT_SECONDS}s")
        print(f"[WARNING] {name} is still terminating after {STOP_WAIT_TIMEOUT_SECONDS}s")

    def _exists(self, read, name):
        try:
            read(name=name, namespace=self.namespace)
        except ApiException as error:
            if error.status == 404:
                return False
            raise
        return True

    def download(self, name, src_path, dst_path):
        resource = self.resource_name(name)
        self._require_exec_ready(resource)
        if src_path[-1] == "/":
            src_path = src_path[:-1]
        src_parent, src_target = os.path.split(src_path)
        # Exec reads stdout as UTF-8 text; encode the binary archive before transfer.
        exec_command = [
            "sh", "-c",
            f"tar cf - -C {shlex.quote(src_parent)} {shlex.quote(src_target)} | base64 | tr -d '\\n'",
        ]
        resp = self._exec_stream(resource, exec_command, f"download {src_path}")
        stderr_chunks = []
        deadline = time.monotonic() + DOWNLOAD_TIMEOUT_SECONDS
        # Decode into a temporary file as chunks arrive: log gathering downloads several pods
        # at once, and holding each archive in memory (encoded and decoded) OOMKilled the
        # manager during the teardown of a 136-client run.
        with tempfile.TemporaryFile() as archive:
            decoder = _Base64Spool(archive, resource, src_path)
            try:
                while resp.is_open():
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out downloading {resource}:{src_path}")
                    resp.update(timeout=1)
                    if resp.peek_stdout():
                        decoder.feed(resp.read_stdout())
                    if resp.peek_stderr():
                        stderr_chunks.append(resp.read_stderr())
            finally:
                resp.close()

            _check_tar_stderr(resource, src_path, "".join(stderr_chunks))
            decoder.finish()
            archive.seek(0)
            with tarfile.open(fileobj=archive) as tar:
                tar.extractall(dst_path)

    def pause(self, name):
        resource = self.resource_name(name)
        # Kubernetes has no container freezer; stop every process but the
        # container's init and the signalling shell itself.
        self._exec_checked(resource, f"pause {resource}", self._signal_deadline(), ["sh", "-c", "kill -STOP -1"])

    def unpause(self, name):
        resource = self.resource_name(name)
        self._exec_checked(resource, f"unpause {resource}", self._signal_deadline(), ["sh", "-c", "kill -CONT -1"])

    @staticmethod
    def _signal_deadline():
        return time.monotonic() + UPLOAD_TIMEOUT_SECONDS

    def peek(self, name, path):
        resource = self.resource_name(name)
        self._require_exec_ready(resource)
        resp = self._exec_stream(resource, ["cat", path], f"read {path}")
        output = ""
        while resp.is_open():
            resp.update(timeout=1)
            if resp.peek_stdout():
                output += resp.read_stdout()
        resp.close()
        return output

    def follow_file(self, name, path):
        resource = self.resource_name(name)

        def connect():
            self._require_exec_ready(resource)
            return self._exec_stream(resource, ["sh", "-c", READ_APPENDS, "read-appends", path], f"follow {path}")

        return PodFile(connect)

    def container_state(self, name):
        resource = self.resource_name(name)
        try:
            pod = self.client.read_namespaced_pod_status(name=resource, namespace=self.namespace)
        except Exception:  # pylint: disable=broad-exception-caught
            return None
        return _format_pod_status(getattr(pod, "status", None))

    def _require_exec_ready(self, name):
        pod = self.client.read_namespaced_pod_status(name=name, namespace=self.namespace)
        if not pod.spec.node_name:
            raise RuntimeError(f"pod {name} is not scheduled onto a node")
        if pod.status.phase != "Running":
            raise RuntimeError(f"pod {name} is in phase {pod.status.phase}; exec requires Running")

    def _exec_stream(self, name, exec_command, action):
        # stream() swaps ApiClient.request only until the connection is opened;
        # the lock serialises that swap on the exec-only client.
        with self._exec_lock:
            try:
                return stream(
                    self._exec_client.connect_get_namespaced_pod_exec,
                    name,
                    self.namespace,
                    command=exec_command,
                    stderr=True,
                    stdin=True,
                    stdout=True,
                    tty=False,
                    _preload_content=False,
                )
            except ApiException as error:
                raise RuntimeError(f"could not {action} on pod {name}: {error}") from error

    def logs(self, name):
        resource = self.resource_name(name)
        return str(self.client.read_namespaced_pod_log(name=resource, namespace=self.namespace))

    def get_pod_resource_usage(self, name):
        """
        Get memory usage of a pod by reading /proc/self/status.
        Returns dict with memory_mb and memory_limit_mb, or None if failed.
        """
        resource = self.resource_name(name)
        try:
            # Read process memory info from /proc
            resp = self._exec_stream(resource, ["cat", "/proc/self/status"], "read /proc/self/status")

            output = ""
            while resp.is_open():
                resp.update(timeout=1)
                if resp.peek_stdout():
                    output += resp.read_stdout()
            resp.close()

            # Parse VmRSS (Resident Set Size - actual RAM used)
            memory_kb = None
            for line in output.split('\n'):
                if line.startswith('VmRSS:'):
                    # Format: "VmRSS:      123456 kB"
                    parts = line.split()
                    if len(parts) >= 2:
                        memory_kb = int(parts[1])
                        break

            if memory_kb is None:
                return None

            # Get pod spec to find memory limit
            pod = self.client.read_namespaced_pod(name=resource, namespace=self.namespace)
            memory_limit_str = pod.spec.containers[0].resources.limits.get('memory', '0Mi')
            # Parse memory limit (e.g., "128Mi" -> 128)
            memory_limit_mb = int(memory_limit_str.replace('Mi', '').replace('Gi', '000'))

            return {
                'memory_mb': memory_kb / 1024,
                'memory_limit_mb': memory_limit_mb,
                'memory_percent': (memory_kb / 1024 / memory_limit_mb * 100) if memory_limit_mb > 0 else 0
            }
        except Exception:
            # Silently fail - pod might be terminating
            return None

    def upload(self, name, src_path, dst_path):
        resource = self.resource_name(name)
        deadline = time.monotonic() + UPLOAD_TIMEOUT_SECONDS
        self._wait_for_running_container(resource, deadline)
        buf = BytesIO()
        with tarfile.open(fileobj=buf, mode="w:tar") as tar:
            tar.add(src_path, arcname=dst_path)
        # write_stdin() truncated the archive whenever it exceeded a websocket
        # frame, and the loop exited before the remote tar had finished, so the
        # payload is staged in text chunks and unpacked with a checked command.
        payload = base64.b64encode(buf.getvalue()).decode("ascii")
        remote_payload = f"/tmp/coinjoin-emulator-upload-{uuid.uuid4().hex}.b64"
        try:
            for offset in range(0, len(payload), UPLOAD_COMMAND_CHUNK_SIZE):
                chunk = payload[offset:offset + UPLOAD_COMMAND_CHUNK_SIZE]
                redirect = ">" if offset == 0 else ">>"
                self._append_upload_chunk(resource, dst_path, deadline, chunk, remote_payload, redirect)
            self._extract_staged_upload(resource, dst_path, deadline, remote_payload)
        except Exception:
            try:
                self._remove_staged_upload(resource, dst_path, deadline, remote_payload)
            except Exception:  # pylint: disable=broad-exception-caught
                pass
            raise

    def _wait_for_running_container(self, name, deadline):
        delay = 1
        while True:
            pod = self.client.read_namespaced_pod_status(name=name, namespace=self.namespace)
            phase = pod.status.phase
            if phase in {"Failed", "Succeeded"}:
                raise StartupError(f"Cannot upload to pod {name}: terminal phase {phase}")
            for container in pod.status.container_statuses or []:
                if container.name != name:
                    continue
                if container.state.terminated is not None:
                    raise StartupError(f"Cannot upload to pod {name}: container terminated")
                if phase == "Running" and container.state.running is not None:
                    return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting to upload to pod {name}: container is not running (phase {phase})")
            sleep(min(delay, remaining))
            delay = min(delay * 2, MAX_POD_POLL_SECONDS)

    def _append_upload_chunk(self, name, dst_path, deadline, chunk, remote_payload, redirect):
        self._exec_checked(
            name,
            f"upload to {name}:{dst_path}",
            deadline,
            ["sh", "-c", f'printf "%s" "$1" {redirect} "$2"', "sh", chunk, remote_payload],
        )

    def _extract_staged_upload(self, name, dst_path, deadline, remote_payload):
        self._exec_checked(
            name,
            f"upload to {name}:{dst_path}",
            deadline,
            [
                "sh",
                "-c",
                'base64 -d "$1" | tar xf - -C /; status=$?; rm -f -- "$1"; exit "$status"',
                "sh",
                remote_payload,
            ],
        )

    def _remove_staged_upload(self, name, dst_path, deadline, remote_payload):
        self._exec_checked(name, f"upload to {name}:{dst_path}", deadline, ["rm", "-f", "--", remote_payload])

    def _exec_checked(self, name, action, deadline, exec_command):
        """Run one command and fail if it wrote to stderr or exited non-zero."""
        stderr_chunks = []
        resp = self._exec_stream(name, exec_command, action)
        try:
            while resp.is_open():
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out: {action}")
                resp.update(timeout=1)
                if resp.peek_stdout():
                    resp.read_stdout()
                if resp.peek_stderr():
                    stderr_chunks.append(resp.read_stderr())
            returncode = getattr(resp, "returncode", None)
        finally:
            resp.close()
        stderr = "".join(stderr_chunks).strip()
        if returncode not in (None, 0) or stderr:
            raise RuntimeError(f"{action} failed" + (f": {stderr}" if stderr else ""))


    def _cleanup_targets(self, items):
        for item in items:
            meta = item.metadata
            if not self._preallocation_uid:
                yield meta.name, {}
            elif meta.uid and any(ref.uid == self._preallocation_uid for ref in meta.owner_references or []):
                # The name can be reused between the list and the delete.
                yield meta.name, {"body": {"preconditions": {"uid": meta.uid}}}

    def cleanup(self, image_prefix=""):
        # without this, the cleaunup fails because of open websocket channel from log gathering
        # but when the fresh client is created, the log gathering fails...
        # "Working" config is letting the cleanup fail and restarting it after run...
        # fresh_client = client.CoreV1Api()
        # self.client = fresh_client
        # return

        managed = self.cleanup_selector()
        try:
            pods = self.client.list_namespaced_pod(namespace=self._namespace, label_selector=managed)
        except ApiException as e:
            print("Error listing pods:", e)
            traceback.print_exc()
            print("Cleanup failed")
            return

        for name, options in self._cleanup_targets(pods.items):
            try:
                print(f"Deleting pod {name}")
                self.client.delete_namespaced_pod(name=name, namespace=self._namespace, **options)
                print(f"Deleted pod {name}")
            except ApiException as e:
                print(f"Failed to delete pod {name}: {e}")
        services = self.client.list_namespaced_service(namespace=self._namespace, label_selector=managed)
        for name, options in self._cleanup_targets(services.items):
            try:
                print("Deleting service", name)
                self.client.delete_namespaced_service(name=name, namespace=self._namespace, **options)
                print("Deleted service", name)
            except ApiException as e:
                print(f"Failed to delete service {name}: {e}")

        if not self.reuse_namespace:
            try:
                print(f"Deleting namespace {self._namespace}")
                self.client.delete_namespace(
                    name=self._namespace, body=client.V1DeleteOptions()
                )
            except ApiException:
                pass
