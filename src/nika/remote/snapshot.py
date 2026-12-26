"""Healthy symptom readings kept in the daemon memory of a case image."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from nika.validation.symptom.types import ProbeSnapshot


@dataclass
class SymptomBaseline:
    """One reading for a single failure, owned by one generation of the lab."""

    session_id: str
    owner: str
    failure: str
    params: BaseModel | None
    before: ProbeSnapshot | None = None
    attrs: dict[str, Any] = field(default_factory=dict)

    def capture(self, instance: Any) -> dict[str, Any]:
        from nika.validation.symptom.contracts import get_symptom_contract
        from nika.validation.symptom.custom import evaluate_custom_baseline
        from nika.validation.symptom.probe import resolve_probe_path, run_probe_snapshot

        params = self.params
        contract = get_symptom_contract(self.failure)
        if contract is None:
            return {"status": "unsupported", "reason": "undeclared symptom"}
        if contract.probe == "custom":
            reading = evaluate_custom_baseline(self.failure, instance, params)
            if reading is None:
                return {"status": "unsupported", "reason": "no custom baseline"}
            ok, evidence = reading
            self.attrs = {
                key: dict(value)
                if key == "audit_state" and isinstance(value, dict)
                else value
                for key, value in vars(instance).items()
                if key.startswith("_audit_") or key == "audit_state"
            }
        else:
            path = resolve_probe_path(
                instance.scenario_name,
                params,
                topo_size=_topo_size(instance),
                net_env=instance.net_env,
            )
            if path is None:
                return {"status": "no_evidence", "reason": "no probe path"}
            self.before = run_probe_snapshot(
                instance.runtime, contract.probe, path, params=params
            )
            ok, evidence = not self.before.extra.get("error"), self.before.as_dict()
        return {"status": "pass" if ok else "fail", "evidence": evidence}

    def check(self, instance: Any, params: Any) -> dict[str, Any]:
        from nika.execution.presence import recheck_artifact_with_retry
        from nika.validation.symptom.evaluate import evaluate_symptom
        from nika.validation.symptom.leftovers import remove_probe_leftovers

        if instance.root_cause_name != self.failure or params != self.params:
            return {"ok": False, "payload": {"error": "Fault differs from baseline"}}
        for key, value in self.attrs.items():
            setattr(instance, key, value)
        ok, evidence = evaluate_symptom(
            instance.runtime,
            self.failure,
            params,
            scenario=instance.scenario_name,
            topo_size=_topo_size(instance),
            before=self.before,
            instance=instance,
        )
        artifact = recheck_artifact_with_retry(instance, params)
        ok = ok and bool(artifact.get("present"))
        # An agent enters this lab next. A failed check keeps the helpers, since
        # the caller repeats it.
        if ok and (dirty := remove_probe_leftovers(instance.runtime)):
            raise RuntimeError(f"Symptom helpers could not be removed from {dirty}")
        return {"ok": ok, "payload": evidence}


def _topo_size(instance: Any) -> str:
    return str(getattr(instance.net_env, "topo_size", "") or "s")
