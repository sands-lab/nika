"""Lab readiness verification helpers for post-deploy net_env checks."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal

from nika.net_env.native_types import BgpPeerQuery as BgpPeerQuery
from nika.probes.exec import exec_or_empty, service_active
from nika.probes.network import http_ok
from nika.probes.results import build_lab_verify_result
from nika.probes.routing import (
    frr_bgp_established_peers,
    frr_ospf_full_router_ids,
    srl_bgp_established_peers,
)
from nika.utils.errors import NikaScenarioError

if TYPE_CHECKING:
    from nika.net_env.base import NetworkEnvBase
    from nika.probes.collection import VerifyCollection
    from nika.runtime.base import LabRuntime

__all__ = [
    "FRR_BGP_PEERS",
    "BgpPeerQuery",
    "LabVerifyTimeoutError",
    "build_lab_verify_result",
    "frr_active_or_heal",
    "frr_bgp_established",
    "frr_bgp_established_peers",
    "frr_bgp_has_established_session",
    "frr_ospf_full_router_ids",
    "k8s_namespace_phase_active",
    "k8s_ready_node_count",
    "k8s_unready_pods",
    "raise_for_k8s_startup_failure",
    "should_heal_frr",
    "sparse_cross_rack_http",
    "srl_bgp_established_peers",
    "verify_lab_with_retry",
]


def _lab_ready_defaults() -> tuple[float, float]:
    """Return the configured startup-verification window and retry delay."""
    try:
        from nika.run_config.loader import get_run_config

        lab = get_run_config().nika.lab
        return float(lab.ready_max_wait_sec), float(lab.ready_retry_delay_sec)
    except Exception:  # noqa: BLE001
        return 180.0, 5.0


# Re-runs frrinit.sh start, which only spawns watchfrr; running daemons keep
# their state and sessions (same command the FRR startup scripts use).
_FRR_HEAL_COMMAND = "service frr start"


def should_heal_frr(
    *, unit_active: bool, zebra_running: bool, already_healed: bool
) -> bool:
    """Decide whether to re-spawn watchfrr on a node whose frr unit is down.

    watchfrr exits for good when none of its daemons answer within its fixed
    55 s startup window (slow boot under host load). The daemons finish
    starting anyway, so routing works while ``systemctl is-active frr`` stays
    ``failed``. Heal only that state, and only once per node.
    """
    return not unit_active and zebra_running and not already_healed


def frr_active_or_heal(
    runtime: LabRuntime,
    host: str,
    healed: set[str] | None = None,
    *,
    timeout: float = 20.0,
) -> bool:
    """Return whether FRR is usable for startup, healing a dead watchfrr once.

    ``healed`` records nodes already healed during this lab's startup
    verification. Pass ``None`` to check without healing.

    Under host load watchfrr can exit while zebra/BGP keep running and the
    ``frr`` systemd unit stays ``failed``. After one heal attempt, treat a
    live zebra process as success so startup verify matches routing reality.
    """
    if service_active(runtime, host, "frr", timeout=timeout):
        return True
    zebra_running = bool(
        exec_or_empty(runtime, host, "pgrep -x zebra", timeout=timeout).strip()
    )
    if healed is None:
        return False
    if should_heal_frr(
        unit_active=False,
        zebra_running=zebra_running,
        already_healed=host in healed,
    ):
        healed.add(host)
        from nika.utils.logger import log_warning_event

        log_warning_event(
            "env_verify_frr_heal",
            f"frr unit not active on {host} while zebra is running "
            f"(watchfrr exited); running '{_FRR_HEAL_COMMAND}' once",
            host=host,
            command=_FRR_HEAL_COMMAND,
        )
        exec_or_empty(runtime, host, _FRR_HEAL_COMMAND, timeout=60.0)
        if service_active(runtime, host, "frr", timeout=timeout):
            return True
        zebra_running = bool(
            exec_or_empty(runtime, host, "pgrep -x zebra", timeout=timeout).strip()
        )
    return zebra_running


def frr_bgp_established(
    runtime: LabRuntime, router: str, *, min_neighbors: int = 1
) -> bool:
    output = exec_or_empty(
        runtime, router, "vtysh -c 'show bgp summary json'", timeout=20
    )
    return len(frr_bgp_established_peers(output)) >= min_neighbors


FRR_BGP_PEERS = BgpPeerQuery(
    "vtysh -c 'show bgp summary json'", frr_bgp_established_peers
)


def frr_bgp_has_established_session(runtime: LabRuntime, router: str) -> bool:
    """Return whether any BGP neighbor is in Established state."""
    return frr_bgp_established(runtime, router, min_neighbors=1)


def k8s_ready_node_count(output: str) -> int:
    ready = 0
    for line in output.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1] == "Ready":
            ready += 1
    return ready


def k8s_unready_pods(output: str) -> list[str] | None:
    """Parse ``kubectl get pods --no-headers`` for pods that are not serving.

    A pod serves when it is Running with all containers ready; finished job
    pods (Completed) are fine. Returns ``None`` when no pod is listed.
    """
    pods = [line.split() for line in output.splitlines() if line.strip()]
    pods = [fields for fields in pods if len(fields) >= 3 and "/" in fields[1]]
    if not pods:
        return None
    unready = []
    for name, ready, status, *_ in pods:
        up, _, total = ready.partition("/")
        if status == "Completed" or (status == "Running" and up == total):
            continue
        unready.append(name)
    return unready


def k8s_namespace_phase_active(output: str) -> bool:
    """True when ``kubectl get ns … -o jsonpath={.status.phase}`` is Active.

    Kathara ``exec`` returns stderr text without raising on NotFound, so a
    substring check like ``"llm-d" in output`` falsely matches error messages.
    """
    return output.strip() == "Active"


# k3s and kubelet log lines that name why a node process exited.
_K3S_FATAL_LINE = re.compile(
    r"level=fatal|leaderelection lost|^F\d{4} |^E\d{4} .*Failed to |^panic: |missing controllers",
    re.M,
)


def k3s_fatal_lines(logs: str) -> list[str]:
    """The last fatal k3s or kubelet lines in a node log."""
    return [line for line in logs.splitlines() if _K3S_FATAL_LINE.search(line)][-5:]


def raise_for_k8s_startup_failure(
    runtime: LabRuntime, containers: Mapping[str, Any]
) -> None:
    """Surface controller bootstrap errors or exited k3s nodes immediately."""
    for node, container in containers.items():
        container.reload()
        if container.status != "running":
            logs = container.logs(tail=2000).decode(errors="replace")
            raise RuntimeError(
                f"k3s node {node!r} exited during startup: "
                f"{container.attrs.get('State', {})}; "
                f"fatal lines: {k3s_fatal_lines(logs)}; {logs[-4000:]}"
            )
    failure = exec_or_empty(
        runtime, "controller", "cat /var/run/startup-failed 2>/dev/null || true"
    ).strip()
    # A busy controller can time out the read; only the marker itself is a failure.
    if failure and not failure.startswith("[TIMEOUT]"):
        log = exec_or_empty(runtime, "controller", "tail -60 /var/log/startup.log")
        raise RuntimeError(f"k3s controller bootstrap failed: {failure}\n{log}")


def _runtime_validation_depth() -> Literal["light", "full"]:
    """Return configured post-deploy verification depth."""
    try:
        from nika.run_config.loader import get_run_config

        return get_run_config().nika.runtime_validation.depth
    except Exception:  # noqa: BLE001
        return "light"


class LabVerifyTimeoutError(NikaScenarioError, RuntimeError):
    """Lab readiness polling exhausted without a verified result."""

    http_status = 500

    def __init__(
        self,
        message: str,
        *,
        last_result: dict[str, Any] | None = None,
        failed_checks: dict[str, bool] | None = None,
        max_wait_sec: float | None = None,
    ) -> None:
        super().__init__(message)
        self.last_result = last_result or {}
        self.failed_checks = failed_checks or {}
        self.max_wait_sec = max_wait_sec


def _verify_sample(verify: Any) -> dict[str, Any] | None:
    """Run one readiness sample; a device that cannot be read yet fails it."""
    try:
        return verify()
    except (RuntimeError, OSError, TimeoutError) as exc:
        return {
            "verified": False,
            "checks": {"verify_completed": False},
            "details": {"verify_error": f"{type(exc).__name__}: {str(exc)[:500]}"},
        }


def verify_lab_with_retry(
    net_env: NetworkEnvBase, *, full: bool = False
) -> dict[str, Any] | None:
    """Poll startup or full lab verification until success or timeout.

    With ``nika.runtime_validation.depth: light`` (default), prefer
    ``startup_verify_lab`` when present. With ``full``, always poll
    ``verify_lab``.

    Returns ``None`` when the scenario defines no startup verification.
    Set ``full=True`` to verify every path after protocol recovery.
    """
    from nika.utils.logger import log_event
    from nika.utils.session_log_summaries import failed_checks_map, summarize_lab_verify

    if full or _runtime_validation_depth() == "full":
        verify = net_env.verify_lab
    else:
        verify = net_env.startup_verify_lab
    k3s_nodes = list(getattr(net_env, "kubernetes_nodes", []) or [])
    k3s_runtime = net_env.get_runtime() if k3s_nodes else None
    k3s_containers = {}
    if k3s_runtime is not None:
        k3s_containers = {node: k3s_runtime.get_container(node) for node in k3s_nodes}
        raise_for_k8s_startup_failure(k3s_runtime, k3s_containers)
    # Scenarios whose protocols can pass one sample mid-convergence declare more.
    stable_passes = max(1, int(getattr(net_env, "VERIFY_STABLE_PASSES", 1)))
    result = _verify_sample(verify)
    if result is None:
        return None
    passes = int(bool(result.get("verified", False)))
    if passes >= stable_passes and not k3s_nodes:
        return result

    default_wait, default_delay = _lab_ready_defaults()
    max_wait_sec = getattr(net_env, "VERIFY_MAX_WAIT_SEC", default_wait)
    retry_delay_sec = getattr(net_env, "VERIFY_RETRY_DELAY_SEC", default_delay)
    started = time.monotonic()
    deadline = started + max_wait_sec
    last_result = result
    # Log immediately, then about every 30s (or each retry if slower).
    progress_interval_sec = max(30.0, float(retry_delay_sec))
    last_progress_log = 0.0

    def _emit_verify_progress(*, force: bool = False) -> None:
        nonlocal last_progress_log
        now = time.monotonic()
        if not force and (now - last_progress_log) < progress_interval_sec:
            return
        last_progress_log = now
        elapsed = now - started
        summary = summarize_lab_verify(last_result)
        message = (
            f"Lab verification pending for {net_env.name} "
            f"({elapsed:.0f}s / {max_wait_sec:.0f}s): {summary}"
        )
        log_event(
            "env_verify_progress",
            message,
            lab_name=net_env.name,
            elapsed_sec=round(elapsed, 1),
            max_wait_sec=max_wait_sec,
            checks=last_result.get("checks"),
            details=last_result.get("details") or {},
            failed_checks=failed_checks_map(last_result.get("checks")),
        )

    if not result.get("verified", False):
        _emit_verify_progress(force=True)

    while time.monotonic() < deadline:
        if k3s_runtime is not None:
            raise_for_k8s_startup_failure(k3s_runtime, k3s_containers)
        result = _verify_sample(verify)
        if result is None:
            raise RuntimeError(
                f"Lab verification stopped returning results for {net_env.name!r}"
            )
        last_result = result
        if k3s_runtime is not None:
            raise_for_k8s_startup_failure(k3s_runtime, k3s_containers)
            complete = (
                exec_or_empty(
                    k3s_runtime,
                    "controller",
                    "test -f /var/run/startup-complete && echo complete",
                ).strip()
                == "complete"
            )
            last_result["checks"]["bootstrap_complete"] = complete
            last_result["verified"] = bool(last_result.get("verified") and complete)
        passes = passes + 1 if last_result.get("verified", False) else 0
        if passes >= stable_passes:
            return last_result
        _emit_verify_progress()
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(remaining, retry_delay_sec))

    failed_checks = failed_checks_map(last_result.get("checks"))
    if k3s_runtime is not None:
        # The outer limit can expire inside a bootstrap stage; name the stage.
        last_result.setdefault("details", {})["bootstrap_log_tail"] = exec_or_empty(
            k3s_runtime, "controller", "tail -40 /var/log/startup.log", timeout=20
        )[-4000:]
    raise LabVerifyTimeoutError(
        f"Lab verification failed for {net_env.name!r} "
        f"within {max_wait_sec}s; failed checks: {failed_checks or last_result}",
        last_result=last_result,
        failed_checks=failed_checks,
        max_wait_sec=max_wait_sec,
    )


def sparse_cross_rack_http(runtime: LabRuntime | VerifyCollection, model: Any) -> bool:
    clients = model.client_endpoints()
    webs = model.web_endpoints()
    if not clients or not webs:
        return False
    src = clients[0]
    dst = next((w for w in webs if w.leaf_id != src.leaf_id), webs[0])
    return http_ok(runtime, src.name, f"http://{dst.ip}/")
