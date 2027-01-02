"""Deployment option fields shared by tasks, sessions and the scenario registry.

Scenarios decide which options they accept; see ``NetEnvSpec.resolve_task_options``
and ``NetEnvSpec.resolve_start_options``.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator

from nika.platforms.spec import Backend, DeviceProfile

PROTOCOL_KEYS = ("igp", "bgp_mode", "rpki")
STACK_KEYS = ("backend", "device_profile")
OPTION_KEYS = (*PROTOCOL_KEYS, *STACK_KEYS)
# Deploy option fields carried on benchmark rows and session scenario params.
DEPLOY_KEYS = ("topo", *OPTION_KEYS)
METRIC_KEYS = ("metric_strategy", "constant_metric")
# Options of ``nika env run`` besides the backend stack.
START_KEYS = ("topo", "igp", *METRIC_KEYS, "bgp_mode", "rpki")
# Net-env constructor kwargs restored from session scenario params; rpki is
# baked into the scenario and backend is resolved separately.
RESTORED_KEYS = (
    *(key for key in DEPLOY_KEYS if key not in ("rpki", "backend")),
    *METRIC_KEYS,
)
UNSET = (None, "", "-")


class DeployOptions(BaseModel):
    """Typed scenario deployment options (topology, routing protocols, and stack)."""

    model_config = ConfigDict(extra="forbid")

    topo: str | None = None
    igp: str | None = None
    metric_strategy: str | None = None
    constant_metric: int | None = None
    bgp_mode: str | None = None
    rpki: bool | None = None
    backend: Backend | str | None = None
    device_profile: DeviceProfile | str | None = None

    @field_validator("backend", mode="before")
    @classmethod
    def _coerce_backend(cls, value: Any) -> Any:
        if value in UNSET:
            return None
        if isinstance(value, Backend):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            try:
                return Backend(normalized)
            except ValueError:
                return normalized
        return value

    @field_validator("device_profile", mode="before")
    @classmethod
    def _coerce_device_profile(cls, value: Any) -> Any:
        if value in UNSET:
            return None
        if isinstance(value, DeviceProfile):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            try:
                return DeviceProfile(normalized)
            except ValueError:
                return normalized
        return value

    def to_start_kwargs(self) -> dict[str, Any]:
        """Return keyword arguments matching ``resolve_start_options``."""
        return {
            "topo": self.topo,
            "igp": self.igp,
            "metric_strategy": self.metric_strategy,
            "constant_metric": self.constant_metric,
            "bgp_mode": self.bgp_mode,
            "rpki": self.rpki,
            "backend": None if self.backend is None else str(self.backend),
            "device_profile": (
                None if self.device_profile is None else str(self.device_profile)
            ),
        }


def parse_rpki(value: Any) -> bool | None:
    if value in UNSET:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid rpki value {value!r}; expected true/false.")


def provided_options(options: dict[str, Any]) -> dict[str, Any]:
    """Normalize the deploy options of a task row; unset fields become ``None``."""
    return {
        key: parse_rpki(options.get(key))
        if key == "rpki"
        else None
        if options.get(key) in UNSET
        else str(options[key])
        for key in DEPLOY_KEYS
    }
