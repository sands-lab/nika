from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from nika.failures.base import Failure, build_verify_result
from nika.failures.rca import FailureGroundTruth


class MultiFaultParams(BaseModel):
    """Resolved injection parameters for a composite multi-fault case."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    sub_params: dict[str, BaseModel | None] = Field(default_factory=dict)


def _scalar(key: str, value: Any) -> str:
    if not isinstance(value, (str, int, float)):
        raise ValueError(f"Multi-fault inject must use scalar values (got {key!r})")
    return str(value)


def split_prefixed_overrides(
    failure_names: list[str],
    *layers: dict[str, Any],
) -> dict[str, dict[str, str]]:
    """Split flat ``failure.field`` overrides or pass through nested mappings."""
    nested: dict[str, dict[str, str]] = {name: {} for name in failure_names}
    unqualified: dict[str, str] = {}
    for key, value in (pair for layer in layers for pair in layer.items()):
        if key in nested and isinstance(value, dict):
            for field, item in value.items():
                nested[key][str(field)] = _scalar(field, item)
            continue
        name, sep, field = str(key).partition(".")
        if sep and name in nested:
            nested[name][field] = _scalar(key, value)
        else:
            unqualified[str(key)] = _scalar(key, value)
    for field, value in unqualified.items():
        owners = [name for name in failure_names if field not in nested[name]]
        if len(owners) == 1:
            nested[owners[0]][field] = value
        elif len(owners) > 1:
            raise ValueError(
                f"Ambiguous --set {field}={value!r} for multi-fault inject; "
                f"use failure.field syntax (candidates: {owners})."
            )
    return nested


class MultiFault(Failure):
    """Composite failure that injects multiple sub-faults sequentially."""

    failure_domain = "multiple_faults"
    root_cause_name: list[str] = []
    Params = MultiFaultParams

    def __init__(
        self,
        sub_faults: list[Failure],
        scenario_name: str,
        failure_names: list[str] | None = None,
        **kwargs,
    ):
        super().__init__(scenario_name, **kwargs)
        self.sub_faults = sub_faults
        self._recovery_pending: list[tuple[str, Failure, Any]] = []
        names = failure_names or []
        self.failure_names = [
            names[i] if i < len(names) else str(fault.root_cause_name)
            for i, fault in enumerate(sub_faults)
        ]
        self._refresh_aggregates()

    @classmethod
    def taxonomy_metadata(cls) -> dict[str, str]:
        return {"failure_domain": "multiple_faults"}

    def parts(
        self, params: MultiFaultParams | None = None
    ) -> Iterator[tuple[str, Failure, BaseModel | None]]:
        """Iterate retained instances with their event labels and resolved inputs."""
        resolved = (
            params if isinstance(params, MultiFaultParams) else self._resolved_params
        )
        inputs = resolved.sub_params if isinstance(resolved, MultiFaultParams) else {}
        for name, fault in zip(self.failure_names, self.sub_faults, strict=True):
            yield name, fault, inputs.get(name)

    def _refresh_aggregates(self) -> None:
        root_names: list[str] = []
        for fault in self.sub_faults:
            name = fault.root_cause_name
            if isinstance(name, str):
                if name:
                    root_names.append(name)
            else:
                root_names.extend(name)
        # MultiFault aggregates sub-fault names into a per-instance list.
        self.root_cause_name = root_names  # pyright: ignore[reportIncompatibleVariableOverride]

    @contextmanager
    def _resolve_parts(self) -> Iterator[None]:
        """Restore all prior targets if any component fails validation."""
        previous = [fault._resolved_params for fault in self.sub_faults]
        try:
            yield
        except BaseException:
            for fault, params in zip(self.sub_faults, previous, strict=True):
                fault._resolved_params = params
            raise

    def resolve_params(
        self,
        params: BaseModel | dict[str, Any] | None = None,
        **overrides: Any,
    ) -> MultiFaultParams:
        typed = params.sub_params if isinstance(params, MultiFaultParams) else {}
        raw = params if isinstance(params, dict) else {}
        nested = split_prefixed_overrides(self.failure_names, raw, overrides)
        inputs: dict[str, Any] = dict(nested)
        for name, model in typed.items():
            if model is not None and name in nested:
                inputs[name] = (
                    model.model_dump(exclude_unset=True) | nested[name]
                    if nested[name]
                    else model
                )
        with self._resolve_parts():
            self._resolved_params = MultiFaultParams(
                sub_params={
                    name: fault.parse_params(inputs[name] or None)
                    for name, fault in zip(
                        self.failure_names, self.sub_faults, strict=True
                    )
                }
            )
        return self._resolved_params

    def resolve_events(
        self, labels: list[str], inputs: list[dict[str, Any]]
    ) -> MultiFaultParams:
        """Resolve independently targeted occurrences of the same failure."""
        with self._resolve_parts():
            self._resolved_params = MultiFaultParams(
                sub_params={
                    label: fault.resolve_params(data)
                    for label, fault, data in zip(
                        labels, self.sub_faults, inputs, strict=True
                    )
                }
            )
        self.failure_names = list(labels)
        return self._resolved_params

    def root_cause_resources(self, params=None):
        from nika.failures.rca import FaultResource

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
                "MultiFault requires resolved parameters before injection."
            )
        for index, (name, fault, parsed) in enumerate(self.parts(resolved)):
            self._recovery_pending.append((name, fault, parsed))
            if parsed is not None:
                fault.inject_fault(parsed)
            else:
                fault.inject_fault()
            if index < len(self.sub_faults) - 1 and fault.MULTI_INJECT_DWELL_SEC:
                time.sleep(fault.MULTI_INJECT_DWELL_SEC)
        self._refresh_aggregates()

    def recover_fault(self, params: MultiFaultParams | None = None) -> dict:
        """Undo attempted injections in reverse order, retaining failed undo steps."""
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
                result = recover(parsed) if parsed is not None else recover()
                if not isinstance(result, dict) or result.get("verified") is not True:
                    results.append({"failure": name, "result": result})
                    break
            except Exception as exc:  # noqa: BLE001 - record failed sub-fault recovery
                results.append({"failure": name, "verified": False, "error": str(exc)})
                break
            results.append({"failure": name, "result": result})
            self._recovery_pending.pop()
        return build_verify_result(
            self,
            not self._recovery_pending,
            {
                "sub_results": results,
                "pending": [name for name, _, _ in self._recovery_pending],
            },
        )

    def verify_fault(self, params: MultiFaultParams | None = None) -> dict:
        """Verify all sub-faults and aggregate results."""
        sub_results = []
        for name, fault, parsed in self.parts(params):
            if hasattr(fault, "verify_fault"):
                verify = fault.verify_fault
                sub_results.append(verify(parsed) if parsed is not None else verify())
            else:
                sub_results.append(
                    {
                        "verified": False,
                        "fault_type": getattr(fault, "root_cause_name", name),
                        "details": {"error": "no verify_fault method"},
                    }
                )
        self._refresh_aggregates()
        return build_verify_result(
            self,
            all(item.get("verified") for item in sub_results),
            {"sub_results": sub_results},
        )

    def recheck_artifact(self, params: MultiFaultParams | None = None) -> dict:
        """Recheck each sub-fault on the instance that injected it."""
        sub_results = []
        errors: list[str] = []
        for name, fault, parsed in self.parts(params):
            recheck = fault.recheck_artifact
            item = recheck(parsed)
            sub_results.append(item)
            if not item.get("present"):
                errors.append(f"{name}: {item.get('error') or 'fault artifact absent'}")
        return {
            "present": not errors,
            "fault": ",".join(self.failure_names) or str(self.root_cause_name),
            "scope": "artifact",
            "evidence": {"sub_results": sub_results},
            "error": "; ".join(errors) or None,
        }

    def get_ground_truth(self) -> FailureGroundTruth:
        from nika.failures.rca.materialize import combine_ground_truth

        self._refresh_aggregates()
        return combine_ground_truth(
            fault.get_ground_truth() for fault in self.sub_faults
        )
