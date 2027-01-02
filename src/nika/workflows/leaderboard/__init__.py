"""Leaderboard APIs; read-only audits do not load optional runtime backends."""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .meta_input import write_submission_templates
    from .pack import PackResult, pack_leaderboard_submission
    from .submit import submit_leaderboard_package
    from .validate import ValidationReport, validate_leaderboard_submission
    from .validate_trajectories import (
        sibling_trajectories_dir,
        validate_trajectory_package,
    )

_EXPORTS = {
    "PackResult": "pack",
    "ValidationReport": "validate",
    "pack_leaderboard_submission": "pack",
    "sibling_trajectories_dir": "validate_trajectories",
    "submit_leaderboard_package": "submit",
    "validate_leaderboard_submission": "validate",
    "validate_trajectory_package": "validate_trajectories",
    "write_submission_templates": "meta_input",
}
__all__ = [
    "PackResult",
    "ValidationReport",
    "pack_leaderboard_submission",
    "sibling_trajectories_dir",
    "submit_leaderboard_package",
    "validate_leaderboard_submission",
    "validate_trajectory_package",
    "write_submission_templates",
]


def __getattr__(name):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(name)
    value = getattr(import_module(f"{__name__}.{module}"), name)
    globals()[name] = value
    return value
