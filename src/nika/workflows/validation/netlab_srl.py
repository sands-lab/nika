"""Bind original negative controls to the generated SR Linux configuration tree."""

import re

import yaml


def bind_srl_runtime(controls, configs):
    """Address the generated SR Linux objects in native runtime controls.

    Static controls mutate the design rendering that Batfish analyzes; these
    commands act on the same objects in the deployed SR Linux configuration.
    """
    bound = []
    for control in controls:
        document = yaml.safe_load(configs[control.node])
        text = "\n".join((*control.commands, *control.recovery))
        rewrite = _binding(control.name, text, document)
        if rewrite is not None:
            control = control.model_copy(
                update={
                    key: tuple(rewrite(c) for c in getattr(control, key))
                    for key in ("commands", "recovery")
                }
            )
        bound.append(control)
    return tuple(bound)


def _binding(control_name: str, text: str, document: dict):
    if control_name == "business-withdrawal":
        match = re.search(r"prefix (\S+) mask-length-range \S+", text)
        if match is None:
            raise ValueError(f"Missing SR Linux binding for {control_name}")
        prefix = match[1]
        routing = document["srl_nokia-routing-policy:routing-policy"]
        business = next(p for p in routing["prefix-set"] if p["name"] == "BUSINESS")
        (row,) = [p for p in business["prefix"] if p["ip-prefix"] == prefix]
        suffix = "mask-length-range " + row["mask-length-range"]

        return lambda command: re.sub(r"mask-length-range \S+", suffix, command)

    if control_name == "loopback-withdrawal" and "ospf instance " in text:
        (instance,) = document["srl_nokia-network-instance:network-instance"]
        name = instance["protocols"]["srl_nokia-ospf:ospf"]["instance"][0]["name"]

        return lambda command: re.sub(
            r"ospf instance \S+ ", f"ospf instance {name} ", command
        )

    if control_name == "export-withdrawal":
        # Export-policy names and first-match statements originate in the
        # solved fixed sketch; upstream uses rpe_<sequence> statement names.
        match = re.search(r"policy (NC-OUT-[0-9]+) ", text)
        if match is None:
            raise ValueError(f"Missing SR Linux binding for {control_name}")
        policy_name = match[1]
        actual_name = policy_name.replace("-", "_")
        routing = document["srl_nokia-routing-policy:routing-policy"]
        (policy,) = [p for p in routing["policy"] if p["name"] == actual_name]
        (statement,) = [s for s in policy["statement"] if s["name"] == "rpe_10"]
        if statement["action"] != {"policy-result": "accept"}:
            raise ValueError("Original export-withdrawal binding is not applicable")

        return lambda command: command.replace(policy_name, actual_name).replace(
            "statement 10 ", "statement rpe_10 "
        )
    return None
