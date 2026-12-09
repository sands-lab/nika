from __future__ import annotations

from collections import Counter
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from nika.problems.base import ProblemBase, build_verify_result
from nika.problems.rca import ProblemGroundTruth


def fault_instance_keys(names: list[str] | tuple[str, ...]) -> list[str]:
    """Stable parameter keys for repeated placements of the same failure.

    Unique failures keep their bare name; repeated ones become ``name[1]``,
    ``name[2]`` and so on, in order.
    """
    totals = Counter(names)
    seen: Counter[str] = Counter()
    keys = []
    for name in names:
        seen[name] += 1
        keys.append(f"{name}[{seen[name]}]" if totals[name] > 1 else name)
    return keys


class MultiFaultParams(BaseModel):
    """Resolved injection parameters for a composite multi-fault case."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    sub_params: dict[str, BaseModel | None] = Field(default_factory=dict)


def split_prefixed_overrides(
    problem_names: list[str],
    overrides: dict[str, Any],
) -> dict[str, dict[str, str]]:
    """Split flat ``problem.field`` overrides or pass through nested mappings."""
    if not overrides:
        return {name: {} for name in problem_names}

    if all(isinstance(value, dict) for value in overrides.values()):
        nested: dict[str, dict[str, str]] = {name: {} for name in problem_names}
        for key, value in overrides.items():
            if key in nested and isinstance(value, dict):
                nested[key] = {str(k): str(v) for k, v in value.items()}
        return nested

    nested = {name: {} for name in problem_names}
    unqualified: dict[str, str] = {}
    for key, value in overrides.items():
        text_key = str(key)
        text_value = str(value)
        if "." in text_key:
            prefix, field = text_key.split(".", 1)
            if prefix in nested:
                nested[prefix][field] = text_value
                continue
        unqualified[text_key] = text_value

    if unqualified:
        for field, value in unqualified.items():
            owners = [name for name in problem_names if field not in nested[name]]
            if len(owners) == 1:
                nested[owners[0]][field] = value
            elif len(owners) > 1:
                raise ValueError(
                    f"Ambiguous --set {field}={value!r} for multi-fault inject; "
                    f"use problem.field syntax (candidates: {owners})."
                )
    return nested


class MultiFaultProblem(ProblemBase):
    """Composite problem that injects multiple sub-faults sequentially."""

    failure_domain = "multiple_faults"
    root_cause_name: list[str] = []
    Params = MultiFaultParams

    def __init__(
        self,
        sub_faults: list[ProblemBase],
        scenario_name: str,
        problem_names: list[str] | None = None,
        **kwargs,
    ):
        super().__init__(scenario_name, **kwargs)
        self.sub_faults = sub_faults
        self._recovery_pending: list[tuple[str, ProblemBase, Any]] = []
        # Health of the restored environment is checked once, after every
        # member is restored, and retried while it fails.
        self._recovery_health_pending = False
        self.problem_names = list(problem_names or [])
        if not self.problem_names:
            self.problem_names = [
                str(getattr(fault, "root_cause_name", f"fault_{idx}"))
                for idx, fault in enumerate(sub_faults)
            ]
        self.problem_names = fault_instance_keys(self.problem_names)
        self._refresh_aggregates()

    @classmethod
    def taxonomy_metadata(cls) -> dict[str, str]:
        return {"failure_domain": "multiple_faults"}

    def _fault_pairs(self) -> list[tuple[str, ProblemBase]]:
        pairs: list[tuple[str, ProblemBase]] = []
        for idx, fault in enumerate(self.sub_faults):
            name = (
                self.problem_names[idx]
                if idx < len(self.problem_names)
                else str(getattr(fault, "root_cause_name", f"fault_{idx}"))
            )
            pairs.append((name, fault))
        return pairs

    def _refresh_aggregates(self) -> None:
        root_names: list[str] = []
        for fault in self.sub_faults:
            name = fault.root_cause_name
            if isinstance(name, str):
                if name:
                    root_names.append(name)
            else:
                root_names.extend(name)
        self.root_cause_name = root_names

    def resolve_params(
        self,
        params: BaseModel | dict[str, Any] | None = None,
        **overrides: Any,
    ) -> MultiFaultParams | None:
        raw: dict[str, Any] = {}
        if isinstance(params, MultiFaultParams):
            return params
        if isinstance(params, dict):
            raw = dict(params)
        raw.update(overrides)
        nested = split_prefixed_overrides(self.problem_names, raw)
        sub_params: dict[str, BaseModel | None] = {}
        for name, fault in self._fault_pairs():
            piece = nested.get(name, {})
            if hasattr(fault, "parse_params"):
                sub_params[name] = fault.parse_params(piece or None)
            else:
                sub_params[name] = None
        resolved = MultiFaultParams(sub_params=sub_params)
        self._resolved_params = resolved
        return resolved

    def root_cause_resources(self, params=None):
        from nika.problems.rca import FaultResource

        resources: list[FaultResource] = []
        for fault in self.sub_faults:
            piece = fault.root_cause_resources(getattr(fault, "_resolved_params", None))
            resources.extend(piece)
        return resources

    def inject_fault(self, params: MultiFaultParams | None = None) -> None:
        if self._recovery_pending:
            raise RuntimeError("Recover pending injections before injecting again.")
        resolved = (
            params if isinstance(params, MultiFaultParams) else self._resolved_params
        )
        if not isinstance(resolved, MultiFaultParams):
            raise ValueError(
                "MultiFaultProblem requires resolved parameters before injection."
            )
        pairs = self._fault_pairs()
        self._recovery_health_pending = True
        for index, (name, fault) in enumerate(pairs):
            parsed = resolved.sub_params.get(name)
            self._recovery_pending.append((name, fault, parsed))
            if parsed is not None:
                fault.inject_fault(parsed)
            else:
                fault.inject_fault()
            if index < len(pairs) - 1 and fault.MULTI_INJECT_DWELL_SEC:
                time.sleep(fault.MULTI_INJECT_DWELL_SEC)
        self._refresh_aggregates()

    def recover_fault(self, params: MultiFaultParams | None = None) -> dict:
        """Undo attempted injections in reverse order, retaining failed undo steps.

        Members restore their artifacts only; the environment's health is
        verified once after the last member, because one member's restored
        artifact alone may not bring service back while another is still
        present.
        """
        from nika.problems.support.recovery import (
            artifact_recovery,
            verify_recovered_environment,
        )

        results = []
        # Stop at a failed step: an older snapshot may otherwise overwrite it.
        while self._recovery_pending:
            name, fault, parsed = self._recovery_pending[-1]
            try:
                recover = getattr(fault, "recover_fault", None)
                if not callable(recover):
                    raise NotImplementedError(
                        f"{name} does not implement recover_fault"
                    )
                with artifact_recovery():
                    result = recover(parsed) if parsed is not None else recover()
                if not isinstance(result, dict) or result.get("verified") is not True:
                    results.append({"problem": name, "result": result})
                    break
            except Exception as exc:
                results.append({"problem": name, "verified": False, "error": str(exc)})
                break
            results.append({"problem": name, "result": result})
            self._recovery_pending.pop()
        health = None
        if not self._recovery_pending and self._recovery_health_pending:
            try:
                health = verify_recovered_environment(self.net_env)
                self._recovery_health_pending = False
            except Exception as exc:
                health = {"verified": False, "error": str(exc)}
        details = {
            "sub_results": results,
            "pending": [name for name, _, _ in self._recovery_pending],
        }
        if health is not None:
            details["environment_health"] = health
        return build_verify_result(
            fault_type=str(self.root_cause_name),
            verified=not self._recovery_pending and not self._recovery_health_pending,
            details=details,
        )

    def verify_fault(self, params: MultiFaultParams | None = None) -> dict:
        """Verify all sub-faults and aggregate results."""
        resolved = (
            params if isinstance(params, MultiFaultParams) else self._resolved_params
        )
        sub_results = []
        all_verified = True
        for name, fault in self._fault_pairs():
            parsed = (
                resolved.sub_params.get(name)
                if isinstance(resolved, MultiFaultParams)
                else None
            )
            if hasattr(fault, "verify_fault"):
                if parsed is not None:
                    r = fault.verify_fault(parsed)
                else:
                    r = fault.verify_fault()
                sub_results.append(r)
                if not r.get("verified", False):
                    all_verified = False
            else:
                all_verified = False
                sub_results.append(
                    {
                        "verified": False,
                        "fault_type": getattr(fault, "root_cause_name", name),
                        "details": {"error": "no verify_fault method"},
                    }
                )
        self._refresh_aggregates()
        return build_verify_result(
            fault_type=str(self.root_cause_name),
            verified=all_verified,
            details={"sub_results": sub_results},
        )

    def recheck_artifact(self, params: MultiFaultParams | None = None) -> dict:
        """Recheck each sub-fault on the instance that injected it."""
        resolved = (
            params if isinstance(params, MultiFaultParams) else self._resolved_params
        )
        sub_results = []
        errors: list[str] = []
        present = True
        for name, fault in self._fault_pairs():
            parsed = (
                resolved.sub_params.get(name)
                if isinstance(resolved, MultiFaultParams)
                else None
            )
            if parsed is not None:
                item = fault.recheck_artifact(parsed)
            else:
                item = fault.recheck_artifact()
            sub_results.append(item)
            if not item.get("present"):
                present = False
                errors.append(f"{name}: {item.get('error') or 'fault artifact absent'}")
        return {
            "present": present,
            "fault": ",".join(self.problem_names) or str(self.root_cause_name),
            "scope": "artifact",
            "evidence": {"sub_results": sub_results},
            "error": None if present else "; ".join(errors),
        }

    def get_ground_truth(self) -> ProblemGroundTruth:
        from nika.problems.rca.materialize import build_multi_ground_truth

        self._refresh_aggregates()
        return build_multi_ground_truth(
            self.sub_faults, failure_domain="multiple_faults"
        )
