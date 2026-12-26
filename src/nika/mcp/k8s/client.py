"""Session-scoped Kubernetes client for the host-side MCP server."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

from kubernetes import client, config
from kubernetes.client.rest import ApiException

from nika.mcp.session_context import get_session_meta, require_session_id
from nika.service.lab.k8s_api import KUBECONFIG_PATH

_REQUEST_TIMEOUT = (5, 30)


def resolve_kubeconfig_path(meta: dict[str, Any] | None = None) -> Path:
    """Return the host kubeconfig path for the bound session."""
    session_meta = meta if meta is not None else get_session_meta()
    metadata = session_meta.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}

    raw = metadata.get("kubeconfig_path")
    if raw:
        path = Path(str(raw))
        if path.is_file():
            return path

    workdir = session_meta.get("runtime_workdir") or (
        session_meta.get("scenario_params") or {}
    ).get("runtime_workdir")
    if workdir:
        path = Path(str(workdir)) / "kubeconfig.yaml"
        if path.is_file():
            return path

    lab_name = session_meta.get("lab_name") or (
        session_meta.get("scenario_params") or {}
    ).get("lab_name")
    if lab_name:
        from nika.config import runtime_dir

        path = runtime_dir() / "kathara" / str(lab_name) / "kubeconfig.yaml"
        if path.is_file():
            return path

    raise FileNotFoundError(
        "No kubeconfig.yaml for this session. "
        "Ensure post_deploy wrote the host kubeconfig for this k8s lab."
    )


class K8sClient:
    """Thin wrapper around the official Kubernetes Python client."""

    def __init__(
        self,
        *,
        kubeconfig: str | Path | None = None,
        apiserver: str | None = None,
    ) -> None:
        self.kubeconfig = str(
            kubeconfig
            if kubeconfig is not None
            else os.environ.get("KUBECONFIG", KUBECONFIG_PATH)
        )
        if apiserver is not None:
            self.apiserver = apiserver
        else:
            try:
                from nika.run_config.loader import get_run_config

                self.apiserver = get_run_config().nika.k8s.apiserver
            except Exception:  # noqa: BLE001
                self.apiserver = None
        self.config_stamp = _stamp(Path(self.kubeconfig))
        self._loaded = False
        self._lock = threading.Lock()

    def close(self) -> None:
        with self._lock:
            if self._loaded:
                self._api_client.close()
                self._loaded = False

    def _ensure_loaded(self) -> None:
        with self._lock:
            if not self._loaded:
                self._load()

    def _load(self) -> None:
        configuration = client.Configuration()
        config.load_kube_config(
            config_file=self.kubeconfig,
            client_configuration=configuration,
        )
        if self.apiserver:
            configuration.host = self.apiserver
        configuration.verify_ssl = False
        self._api_client = client.ApiClient(configuration)
        try:
            self._core = client.CoreV1Api(self._api_client)
            self._networking = client.NetworkingV1Api(self._api_client)
            self._discovery = client.DiscoveryV1Api(self._api_client)
        except Exception:
            self._api_client.close()
            raise
        self._loaded = True

    @property
    def core(self) -> client.CoreV1Api:
        self._ensure_loaded()
        return self._core

    @property
    def networking(self) -> client.NetworkingV1Api:
        self._ensure_loaded()
        return self._networking

    @property
    def discovery(self) -> client.DiscoveryV1Api:
        self._ensure_loaded()
        return self._discovery

    def list_nodes(self) -> list[dict[str, Any]]:
        nodes: list[dict[str, Any]] = []
        for item in self.core.list_node(_request_timeout=_REQUEST_TIMEOUT).items:
            status = item.status or client.V1NodeStatus()
            conditions = {
                (c.type or ""): (c.status or "") for c in (status.conditions or [])
            }
            internal_ip = next(
                (
                    addr.address
                    for addr in (status.addresses or [])
                    if addr.type == "InternalIP"
                ),
                None,
            )
            nodes.append(
                {
                    "name": item.metadata.name if item.metadata else "",
                    "ready": conditions.get("Ready") == "True",
                    "schedulable": not bool(
                        item.spec.unschedulable if item.spec else False
                    ),
                    "internal_ip": internal_ip,
                    "conditions": conditions,
                }
            )
        return nodes

    def list_events(
        self,
        *,
        namespace: str | None = None,
        field_selector: str | None = None,
        all_namespaces: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if all_namespaces:
            payload = self.core.list_event_for_all_namespaces(
                field_selector=field_selector or None,
                limit=limit,
                _request_timeout=_REQUEST_TIMEOUT,
            )
        else:
            ns = namespace or "default"
            payload = self.core.list_namespaced_event(
                ns,
                field_selector=field_selector or None,
                limit=limit,
                _request_timeout=_REQUEST_TIMEOUT,
            )
        events: list[dict[str, Any]] = []
        for item in payload.items:
            meta = item.metadata or client.V1ObjectMeta()
            involved = item.involved_object
            events.append(
                {
                    "namespace": meta.namespace or "",
                    "name": meta.name or "",
                    "type": item.type or "",
                    "reason": item.reason or "",
                    "message": item.message or "",
                    "count": item.count,
                    "last_timestamp": str(item.last_timestamp or item.event_time or ""),
                    "involved_object": {
                        "kind": involved.kind if involved else "",
                        "name": involved.name if involved else "",
                        "namespace": involved.namespace if involved else "",
                    },
                }
            )
        return events

    def list_services(
        self,
        *,
        namespace: str | None = None,
        all_namespaces: bool = False,
    ) -> list[dict[str, Any]]:
        if all_namespaces:
            payload = self.core.list_service_for_all_namespaces(
                _request_timeout=_REQUEST_TIMEOUT
            )
        else:
            payload = self.core.list_namespaced_service(
                namespace or "default", _request_timeout=_REQUEST_TIMEOUT
            )
        services: list[dict[str, Any]] = []
        for item in payload.items:
            meta = item.metadata or client.V1ObjectMeta()
            spec = item.spec or client.V1ServiceSpec()
            ports = []
            for entry in spec.ports or []:
                ports.append(
                    {
                        "name": entry.name or "",
                        "port": entry.port,
                        "target_port": entry.target_port,
                        "protocol": entry.protocol or "TCP",
                    }
                )
            services.append(
                {
                    "name": meta.name or "",
                    "namespace": meta.namespace or "",
                    "type": spec.type or "",
                    "cluster_ip": spec.cluster_ip or "",
                    "selector": dict(spec.selector or {}),
                    "ports": ports,
                }
            )
        return services

    def get_endpoints(
        self, service: str, *, namespace: str = "default"
    ) -> dict[str, Any]:
        slices = self.discovery.list_namespaced_endpoint_slice(
            namespace,
            _request_timeout=_REQUEST_TIMEOUT,
            label_selector=f"kubernetes.io/service-name={service}",
        )
        addresses: list[str] = []
        ports: list[dict[str, Any]] = []
        for slice_item in slices.items:
            for endpoint in slice_item.endpoints or []:
                conditions = endpoint.conditions
                ready = True if conditions is None else bool(conditions.ready)
                if not ready:
                    continue
                for address in endpoint.addresses or []:
                    if address not in addresses:
                        addresses.append(address)
            for port in slice_item.ports or []:
                ports.append(
                    {
                        "name": port.name or "",
                        "port": port.port,
                        "protocol": port.protocol or "TCP",
                    }
                )
        try:
            svc = self.core.read_namespaced_service(
                service, namespace, _request_timeout=_REQUEST_TIMEOUT
            )
            spec: client.V1ServiceSpec | None = getattr(svc, "spec", None)
            cluster_ip = (spec.cluster_ip if spec else "") or ""
        except ApiException:
            cluster_ip = ""
        return {
            "service": service,
            "namespace": namespace,
            "cluster_ip": "" if cluster_ip in ("", "None") else cluster_ip,
            "addresses": addresses,
            "ports": ports,
        }

    def get_network_policies(
        self,
        *,
        namespace: str | None = None,
        name: str | None = None,
        all_namespaces: bool = False,
    ) -> Any:
        if name:
            ns = namespace or "default"
            item = self.networking.read_namespaced_network_policy(
                name, ns, _request_timeout=_REQUEST_TIMEOUT
            )
            return self._api_client.sanitize_for_serialization(item)
        if all_namespaces:
            payload = self.networking.list_network_policy_for_all_namespaces(
                _request_timeout=_REQUEST_TIMEOUT
            )
        else:
            payload = self.networking.list_namespaced_network_policy(
                namespace or "default", _request_timeout=_REQUEST_TIMEOUT
            )
        return [
            {
                "name": (item.metadata.name if item.metadata else ""),
                "namespace": (item.metadata.namespace if item.metadata else ""),
                "pod_selector": self._api_client.sanitize_for_serialization(
                    item.spec.pod_selector if item.spec else {}
                ),
                "policy_types": list(item.spec.policy_types or []) if item.spec else [],
            }
            for item in payload.items
        ]


_CLIENTS: dict[str, tuple[tuple[int, int] | None, K8sClient]] = {}
_CLIENTS_LOCK = threading.Lock()


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_mtime_ns


def get_client() -> K8sClient:
    """Invalidate an API connection when its deployment or credentials change."""
    from nika.config import sessions_dir

    session_id = require_session_id()
    with _CLIENTS_LOCK:
        cached = _CLIENTS.get(session_id)
        kubeconfig = None
        runtime = _stamp(sessions_dir() / f"{session_id}.json")
        if cached is not None:
            stamp, previous = cached
            if stamp == runtime and previous.config_stamp == _stamp(
                Path(previous.kubeconfig)
            ):
                # A runtime document is atomically replaced on rebind. Without one,
                # recheck the resolved deployment before reusing a connection.
                if runtime is not None or not previous._loaded:
                    return previous
                kubeconfig = resolve_kubeconfig_path()
                if kubeconfig == Path(previous.kubeconfig):
                    return previous
            del _CLIENTS[session_id]
            previous.close()
        client_obj = K8sClient(kubeconfig=kubeconfig or resolve_kubeconfig_path())
        _CLIENTS[session_id] = (runtime, client_obj)
        return client_obj


def reset_client(session_id: str | None = None) -> None:
    """Close cached clients (all, or one session)."""
    with _CLIENTS_LOCK:
        for key in list(_CLIENTS) if session_id is None else [session_id]:
            cached = _CLIENTS.pop(key, None)
            if cached is not None:
                cached[1].close()
