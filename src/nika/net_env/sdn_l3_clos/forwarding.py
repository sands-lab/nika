"""NetKAT frontend of the ONOS-programmed OpenFlow fabric."""

from contextlib import contextmanager

from nika.net_env.sdn_l3_clos.fabric_manager.forwarding_rules import (
    build_forwarding_rules,
)
from nika.utils.polling import wait_until
from nika.validation.netkat.adapters import openflow_network
from nika.validation.netkat.frontend import ForwardingFrontend


@contextmanager
def _drop_destination(backend, ep, mutated, timeout):
    from nika.net_env.sdn_l3_clos.fabric_manager.apply import (
        install_onos_flow_body,
        onos_batch_resilient,
        onos_json,
    )

    # Controller-owned rules survive ONOS reconciliation during a
    # complete predicate scan, including larger topology sizes.
    body = install_onos_flow_body(mutated["flows"][-1], {})
    if body is None:
        raise ValueError("Cannot encode the declared OpenFlow counterexample")
    flow_path = f"/onos/v1/flows/{body['deviceId']}"
    onos_batch_resilient(
        backend,
        [("POST", flow_path, body)],
        operation="counterexample install",
    )
    installed = []

    def counterexample_ready():
        installed[:] = [
            f
            for f in onos_json(backend, flow_path).get("flows", [])
            if f.get("priority") == body["priority"]
            and any(
                c.get("type") == "IPV4_DST" and c.get("ip") == f"{ep.address}/32"
                for c in f.get("selector", {}).get("criteria", [])
            )
            # ONOS serializes an empty drop treatment as NOACTION.
            and all(
                instruction.get("type") == "NOACTION"
                for instruction in f.get("treatment", {}).get("instructions", [])
            )
            and f.get("state") == "ADDED"
        ]
        return len(installed) == 1

    if not wait_until(counterexample_ready, timeout):
        raise RuntimeError("ONOS did not install the declared counterexample")
    flow_id = installed[0]["id"]
    try:
        yield
    finally:
        onos_batch_resilient(
            backend,
            [("DELETE", f"{flow_path}/{flow_id}", None)],
            operation="counterexample restore",
        )


def openflow_frontend(model) -> ForwardingFrontend:
    return ForwardingFrontend(
        model=model,
        build_candidate=build_forwarding_rules,
        network=openflow_network,
        program=None,
        lose_route=_drop_destination,
    )
