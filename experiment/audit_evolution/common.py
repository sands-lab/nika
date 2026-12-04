"""Paths, run order, model endpoint settings, and the bwrap sandbox for the audit agent."""

from __future__ import annotations

import json
import os
import random
from pathlib import Path

ROOT = Path(os.environ.get("AUDIT_EVO_ROOT", "audit-evolution"))
DATA = ROOT / "data"
SANDBOX = ROOT / "sandbox"
TREE = SANDBOX / "tree"  # 0.2.0 release code + audit library, empty KB
REPO = SANDBOX / "repo"  # git objects of the recorded commits only
PYTHON = TREE / ".venv" / "bin" / "python"
SKILL = TREE / ".agents" / "skills" / "nika-submission-audit"
EMPTY_KB = TREE / "src" / "nika" / "audit" / "kb_data"
# A self-contained scoring snapshot (freeze_inputs.py): ground truth, plants, the
# starting KB, trial lists and the consumed judge verdicts are read from it.
FROZEN = (
    Path(os.environ["AUDIT_EVO_FROZEN"]) if os.environ.get("AUDIT_EVO_FROZEN") else None
)


# Arms that carry the accepted knowledge base and lessons from step to step. Replay,
# scoring and gated scoring all decide "earlier record" from this one set.
MEMORY_ARMS = frozenset({"ours", "ours2", "ours2c"})
# Part B arms with explicit current-batch evaluation checks; they run only on
# validated synthetic Part B batches (see check_partb_bench).
CHECK_ARMS = frozenset({"b1c", "ours2c"})
PARTB_REGISTRY = (
    Path(__file__).resolve().parent / "protocols" / "followup-v1" / "partb_inputs.json"
)


def check_partb_bench(bench: str, arm: str) -> None:
    """Refuse Part B arms or benches unless the bench is a registered, validated batch.

    A Part B bench (name ``partb-*``) must resolve to ``<batch>/packages`` of a batch
    listed in PARTB_REGISTRY whose manifest hash matches and whose validation report
    has no failures. CHECK_ARMS run only on such benches.
    """
    import hashlib

    is_partb = bench.startswith("partb-")
    if arm in CHECK_ARMS and not is_partb:
        raise SystemExit(
            f"arm {arm} runs only on validated Part B benches, not {bench}"
        )
    if not is_partb:
        return
    reg = json.loads(PARTB_REGISTRY.read_text()).get(bench)
    if not reg:
        raise SystemExit(f"{bench} is not in {PARTB_REGISTRY}")
    batch = ROOT / reg["batch"]
    if benchmark_dir(bench).resolve() != (batch / "packages").resolve():
        raise SystemExit(f"{bench} does not resolve to {batch}/packages")
    digest = hashlib.sha256((batch / "manifest.sha256").read_bytes()).hexdigest()
    if digest != reg["manifest_sha256"]:
        raise SystemExit(f"{batch} manifest changed since registration")
    report = json.loads((ROOT / reg["validation"]).read_text())
    if report.get("failures"):
        raise SystemExit(f"{batch} failed validation: {report['failures']}")


def check_partb_model(bench: str, alias: str) -> None:
    """Refuse a Part B step unless the model is the one partb_config.json names.

    The model tag must be set explicitly (AUDIT_EVO_MODEL), resolve to the configured
    alias, and keep runs and caches under that tag, so no step falls back to another
    model or mixes its artifacts with another model's.
    """
    if not bench.startswith("partb-"):
        return
    cfg = json.loads((PARTB_REGISTRY.parent / "partb_config.json").read_text())
    if os.environ.get("AUDIT_EVO_MODEL") != cfg["model_tag"]:
        raise SystemExit(f"set AUDIT_EVO_MODEL={cfg['model_tag']} for Part B")
    if alias != cfg["model_alias"] or ALIAS.get(MODEL_TAG) != alias:
        raise SystemExit(f"alias {alias} is not the configured {cfg['model_alias']}")
    for p in (RUNS, CACHE):
        if MODEL_TAG not in p.parts:
            raise SystemExit(f"{p} is not a {MODEL_TAG} directory")


def check_partb_shared(
    bench: str, run: str, review: Path, kb_start: Path | None = None
) -> None:
    """On a Part B pilot bench, stop before Verify unless this step's memory-independent
    pipeline output (scan findings, groups, verdicts on shared groups) equals Phase A's.

    Development benches are not gated. Which groups an arm judges, and everything after,
    are treatment effects and are not compared.
    """
    if not bench.startswith("partb-"):
        return
    reg = json.loads(PARTB_REGISTRY.read_text())[bench]
    import hashlib
    import sys as _sys

    if PHASE_A:
        # A development step paired with a frozen Phase A of this model.
        shared_file = PHASE_A / "shared_outputs.json"
        meta = json.loads((PHASE_A / "meta.json").read_text())
        if meta.get("model_tag") != MODEL_TAG or meta.get("bench") != bench:
            raise SystemExit(f"{PHASE_A} was made for {meta}, not {MODEL_TAG}/{bench}")
        want = (PHASE_A / "shared_outputs.sha256").read_text().split()[0]
    elif reg.get("role") != "pilot":
        return
    else:
        shared_file = ROOT / reg["batch"] / "phase_a" / "shared_outputs.json"
        want = reg.get("shared_outputs_sha256")
    if not shared_file.exists() or not want:
        raise SystemExit(
            f"{bench}: Phase A output is not frozen; run partb_phase_a.py first"
        )
    if hashlib.sha256(shared_file.read_bytes()).hexdigest() != want:
        raise SystemExit(f"{bench}: Phase A output changed since it was frozen")
    _sys.path.insert(0, str(PARTB_REGISTRY.parent))
    from compare_scan_inputs import diff_outputs, judge_prompt_hash

    entries = json.loads(shared_file.read_text())
    if run not in entries:
        raise SystemExit(f"{bench} {run}: no Phase A entry for this run")
    unchanged = kb_start is None or judge_prompt_hash(kb_start) == judge_prompt_hash(
        EMPTY_KB
    )
    bad = diff_outputs(entries[run], review, prompt_unchanged=unchanged)
    if bad:
        raise SystemExit(
            f"{bench} {run}: pipeline output differs from Phase A: {bad[:5]}"
        )


def dep(rel: str, live: Path) -> Path:
    """A scoring dependency: the snapshot's copy when scoring a snapshot."""
    return FROZEN / rel if FROZEN else live


# An OpenAI-compatible endpoint that also serves the Anthropic Messages API for
# Claude Code; the key file holds its bearer token.
LLM_URL = os.environ.get("AUDIT_EVO_LLM_URL", "http://127.0.0.1:8000")
LLM_KEY_FILE = Path(
    os.environ.get("AUDIT_EVO_LLM_KEY_FILE", Path.home() / ".config" / "nika-audit" / "llm.key")
).expanduser()
OPENAI_URL = "https://api.openai.com/v1"
OPENAI_KEY_FILE = Path.home() / ".config" / "nika-audit" / "openai.key"

# Runs, results and caches of different auditor models stay apart.
MODEL_TAG = os.environ.get("AUDIT_EVO_MODEL", "qwen3.8")
# Scoring a snapshot defaults these to the snapshot and refuses live runs.
RUNS = Path(
    os.environ.get("AUDIT_EVO_RUNS")
    or (FROZEN / "runs" if FROZEN else ROOT / "runs" / MODEL_TAG)
)
RESULTS = Path(
    os.environ.get("AUDIT_EVO_RESULTS")
    or (FROZEN / "results" if FROZEN else ROOT / "results" / MODEL_TAG)
)
if FROZEN and not RUNS.resolve().is_relative_to(FROZEN.resolve()):
    raise SystemExit(
        f"AUDIT_EVO_FROZEN={FROZEN} but AUDIT_EVO_RUNS={RUNS} is outside it"
    )
CACHE = ROOT / "cache" / MODEL_TAG
# Frozen Phase A directory that development Part B steps must reproduce (optional).
PHASE_A = (
    Path(os.environ["AUDIT_EVO_PHASE_A"])
    if os.environ.get("AUDIT_EVO_PHASE_A")
    else None
)


def benchmark_dir(name: str) -> Path:
    """Trajectory packages of one benchmark, one directory per evaluation run."""
    return DATA / name


def runs(benchmark: str) -> list[str]:
    return sorted(p.name for p in benchmark_dir(benchmark).iterdir() if p.is_dir())


def order(benchmark: str, seed: int) -> list[str]:
    """Seed 0 is date order; other seeds shuffle the runs.

    A Part B batch with order_version 2 or later fixes its orders in truth/orders.json:
    replay seed k audits order k, the same order its scoring reads.
    """
    if benchmark.startswith("partb-"):
        reg = json.loads(PARTB_REGISTRY.read_text())[benchmark]
        orders = json.loads((Path(reg["batch"]) / "truth" / "orders.json").read_text())
        if orders.get("order_version", 1) >= 2:
            if not 0 <= seed < len(orders["orders"]):
                raise SystemExit(
                    f"{benchmark} has orders 0-{len(orders['orders']) - 1}"
                )
            return list(orders["orders"][seed])
    names = runs(benchmark)
    if seed:
        random.Random(seed).shuffle(names)
    return names


def token() -> str:
    return LLM_KEY_FILE.read_text().strip()


def llm_env(alias: str) -> dict[str, str]:
    """Environment for the pipeline's chat calls and the audit agent.

    ``openai/<model>`` uses the OpenAI API; any other alias is a model name on the
    configured endpoint, also used by Claude Code through its Messages endpoint.
    """
    if alias.startswith("openai/"):
        key = OPENAI_KEY_FILE.read_text().strip()
        return {
            "NIKA_AUDIT_LLM_URL": OPENAI_URL,
            "NIKA_AUDIT_LLM_MODEL": alias.removeprefix("openai/"),
            "NIKA_AUDIT_LLM_KEY": key,
            "OPENAI_API_KEY": key,
            "AUDIT_EVO_MODEL": MODEL_TAG,
        }
    t = token()
    return {
        "NIKA_AUDIT_LLM_URL": f"{LLM_URL}/v1",
        "NIKA_AUDIT_LLM_MODEL": alias,
        "NIKA_AUDIT_LLM_KEY": t,
        "AUDIT_EVO_HEADERS": os.environ.get("AUDIT_EVO_HEADERS", "{}"),
        "AUDIT_EVO_MODEL": MODEL_TAG,
        "OPENAI_API_KEY": t,
        "ANTHROPIC_BASE_URL": LLM_URL,
        "ANTHROPIC_AUTH_TOKEN": t,
        "ANTHROPIC_MODEL": alias,
        "ANTHROPIC_SMALL_FAST_MODEL": alias,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_AUTOUPDATER": "1",
    }


def bwrap(readonly: list[Path], writable: list[Path], env: dict[str, str]) -> list[str]:
    """Command prefix that hides /home, /workspace and /tmp except the listed paths.

    The audit agent must not read the production knowledge base, the ground truth,
    or the user's Claude configuration and memory.
    """
    home = Path.home()
    cmd = [
        "bwrap",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/home",
        "--tmpfs",
        "/workspace",
        "--tmpfs",
        "/tmp",
        "--tmpfs",
        "/srv",
        "--unshare-pid",
        "--die-with-parent",
        "--clearenv",
    ]
    for p in [
        home / ".local" / "share" / "uv",
        home / ".local" / "share" / "claude",
        home / ".local" / "bin",
        *readonly,
    ]:
        cmd += ["--ro-bind", str(p.resolve()), str(p)]
    for p in writable:
        cmd += ["--bind", str(p), str(p)]
    base = {
        "HOME": str(home),
        "PATH": f"{PYTHON.parent}:{home}/.local/bin:/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "TERM": "dumb",
    }
    for k, v in {**base, **env}.items():
        cmd += ["--setenv", k, v]
    return cmd


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


# The model name of each auditor model on the endpoint.
ALIAS = {
    "qwen3.8": "Qwen3.8-27B-FP8",
    "deepseek-v4-flash": "DeepSeek-V4-Flash",
}
