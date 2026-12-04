"""Bind the published Clos to NIKA's native deployment and verification paths."""

from functools import partial

from nika.net_env.contract import ValidationReport
from nika.net_env.isp.kathara.verify import verify_isp_contract
from nika.net_env.srl_validation import verify_srl_contract


def routeros_multipath(config, paths):
    lines = config.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("/routing bgp instance add "):
            lines[index] = f"{line} multipath={paths}"
    return "\n".join(lines) + "\n"


def observe_srl(runtime, *, contract, plan=None):
    packets = tuple(intent for intent in contract.intents if intent.source)
    routing = tuple(intent for intent in contract.intents if not intent.source)
    reports = [
        verifier(
            runtime,
            contract=contract.model_copy(update={"intents": intents}),
            plan=plan,
        )
        for verifier, intents in (
            (verify_isp_contract, packets),
            (verify_srl_contract, routing),
        )
        if intents
    ]
    verifier = "clos-srl-runtime"
    rows = {
        row.intent: row.model_copy(
            update={
                "verifier": verifier,
                "evidence": {**row.evidence, "platform_verifier": row.verifier},
            }
        )
        for report in reports
        for row in report.results
    }
    return ValidationReport.from_results(
        contract, verifier, [rows[intent.id] for intent in contract.intents]
    )


def _configure_srl(configure, output, node):
    log = output / f"boot-{node}.log"
    try:
        configure(node)
    except (RuntimeError, ValueError, OSError) as exc:
        log.write_text(str(exc) + "\n")
        raise
    log.write_text("RQ1_SRL_READY\n")


def startup_srl(env, output):
    env._configure_srl = partial(_configure_srl, env._configure_srl, output)
    try:
        env.deploy()
    except (RuntimeError, ValueError, OSError) as exc:
        logs = {
            node: (output / f"boot-{node}.log").read_text()
            for node in env.routers
            if (output / f"boot-{node}.log").is_file()
        }
        committed = sum("RQ1_SRL_READY" in log for log in logs.values())
        errors = {node: log for node, log in logs.items() if "RQ1_SRL_READY" not in log}
        if not errors:
            raise
        (output / "containerlab-setup.log").write_text(str(exc) + "\n")
        return False, errors, committed
    return True, {}, len(env.routers)
