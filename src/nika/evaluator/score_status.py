"""Trial score_status taxonomy and submission-first resolution.

Decision order (one question first: is there ``submission.json``?):

- Has submission → grade normally (``scored``) or ``grading_error`` on GT/scorer failure.
- No submission → ``infra_error`` when ground truth is missing (env/inject never
  completed) or when there is clear infra evidence; else ``no_submission``.

Cleanup-phase infra after a successful submit does not override grading.
Ambiguous post-inject failures default to ``no_submission``.
"""

from __future__ import annotations

import re
from typing import Any

from nika.engine_protocol import SCORE_STATUSES, ScoreStatus

__all__ = [
    "PRIMARY_METRIC",
    "SCORE_KEYS",
    "SCORE_STATUSES",
    "ScoreStatus",
    "infer_score_status_from_artifacts",
    "is_infra_error_evidence",
    "null_scores",
    "resolve_score_status",
    "scores_for_status",
    "zero_scores",
]

PRIMARY_METRIC = "rca_f1"

SCORE_KEYS = (
    "detection_score",
    "localization_accuracy",
    "localization_precision",
    "localization_recall",
    "localization_f1",
    "rca_accuracy",
    "rca_precision",
    "rca_recall",
    "rca_f1",
    "fault_type_precision",
    "fault_type_recall",
    "fault_type_f1",
)

# Narrow allowlist: clear infra / LLM / MCP failures only.
_INFRA_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\b(?:HTTP(?:/\d(?:\.\d)?|\s+status)?\s+|"
        r"status(?:\s+code)?\s*[:=]?\s*|error code\s*:\s*)"
        r"(?:401|403|429|500|502|503|504|529)\b",
        r"\b429\b[^\n]*\b(?:rate[ _-]?limit|quota|too many requests)\b",
        r"\b(?:500 Internal Server Error|502 Bad Gateway|"
        r"503 Service Unavailable|504 Gateway Timeout|529 Overloaded)\b",
        r"\b(?:rate[ -]?limit (?:exceeded|reached)|authentication failed|"
        r"(?:invalid|incorrect|missing) API[ _-]key)\b",
        r"\b(?:ProviderError|APIConnectionError|APITimeoutError|APIStatusError|"
        r"RateLimitError|AuthenticationError|ServiceUnavailableError|InternalServerError|"
        r"RemoteProtocolError|ClientConnectorError|overloaded_error|rate_limit_error)\b",
        r"\b(?:Connection(?:Reset|Refused)?Error|ConnectTimeout|ConnectError|"
        r"ReadTimeout|ECONNRESET)\b",
        r"\bhttpx\.(?:WriteTimeout|PoolTimeout)\b",
        r"\b(?:connection (?:reset|refused|aborted)|stream disconnected)\b",
        r"\b(?:LLM|API|HTTP)(?:\s+(?:request|call|endpoint|provider|server|connection))?"
        r"\s+(?:timed out|timeout|overloaded|unavailable)\b",
        r"\btimed out waiting for (?:an? |the )?(?:LLM|API|MCP|HTTP)\b",
        r"\b(?:Fast)?MCP\s+(?:error|(?:server|connection|transport|session|gateway)\b"
        r"[^\n]*\b(?:error|failed|closed|disconnected|unavailable|timed out|timeout))\b",
        r"\b(?:deploy(?:ment)?\s+failed|lab\s+start\s+failed)\b",
        r"\b(?:kathara\s+(?:deploy|start|wipe)|containerlab\s+(?:deploy|destroy))"
        r"\b[^\n]*\b(?:failed|error|timed out)\b",
        r"\b(?:kathara|containerlab|docker)\s+(?:error|failed)\b",
        r"\bdocker daemon\b[^\n]*\b(?:unavailable|failed|error|not running)\b",
        r"\bkubectl\b[^\n]*\b(?:connection refused|unable to connect|timed out)\b",
        r"\b(?:ENOMEM|out of memory|cannot allocate memory|no space left on device)\b",
        r"\b(?:network (?:is )?unreachable|temporary failure in name resolution|"
        r"DNS\s+(?:lookup|resolution)\s+failed)\b",
        r"\b(?:TLS\s+(?:handshake\s+(?:failed|error|failure|timeout)|error|failure)|"
        r"SSL(?:Error|CertVerificationError))\b",
    )
)


# Absolute filesystem paths can embed case identifiers and error terms.
_PATH_RE = re.compile(r"(?<![\w:/])/[^\s'\"]+")


def zero_scores() -> dict[str, float]:
    return {key: 0.0 for key in SCORE_KEYS}


def null_scores() -> dict[str, None]:
    return {key: None for key in SCORE_KEYS}


def scores_for_status(status: ScoreStatus) -> dict[str, float | None]:
    if status == "scored":
        raise ValueError("scored trials carry computed metric values, not placeholders")
    if status == "no_submission":
        return dict(zero_scores())
    return dict(null_scores())


def is_infra_error_evidence(error: BaseException | str | None) -> bool:
    """Return True only when the failure text clearly indicates infra / LLM / MCP."""
    if error is None:
        return False
    text = _PATH_RE.sub(" ", str(error)).strip()
    if not text:
        return False
    return any(pat.search(text) for pat in _INFRA_PATTERNS)


def resolve_score_status(
    *,
    has_submission: bool,
    grading_failed: bool = False,
    infra_evidence: bool = False,
    has_ground_truth: bool = True,
) -> ScoreStatus:
    """Submission-first score_status resolution.

    Missing ground truth with no submission means env/inject never completed,
    which is treated as ``infra_error`` even without an ``agent_error`` string.
    """
    if has_submission:
        return "grading_error" if grading_failed else "scored"
    if not has_ground_truth or infra_evidence:
        return "infra_error"
    return "no_submission"


def infer_score_status_from_artifacts(
    *,
    has_submission: bool,
    agent_error: str | None = None,
    run_meta: dict[str, Any] | None = None,
    grading_failed: bool = False,
    has_ground_truth: bool = True,
) -> ScoreStatus:
    """Infer status for live finalize from session artifacts."""
    meta = run_meta or {}
    err = agent_error if agent_error is not None else meta.get("agent_error")
    infra = is_infra_error_evidence(err if isinstance(err, str) else None)
    return resolve_score_status(
        has_submission=has_submission,
        grading_failed=grading_failed,
        infra_evidence=infra,
        has_ground_truth=has_ground_truth,
    )
