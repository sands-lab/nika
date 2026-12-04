"""Recall against the 93 historical reference issues, with the historical LLM mapper.

Reuses the prompt and the reference and issue rendering of
``experiment/submission_audit/map_issues.py`` (whose audit library is no longer on
this branch) so that a replay can be compared with the earlier 77/93 result. Every
record an arm kept in any step is mapped once; recall is the share of the 93
reference issues that at least one record maps to.
"""

from __future__ import annotations

import os
import argparse
import hashlib
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as C  # noqa: E402

OLD = Path(__file__).resolve().parents[1] / "submission_audit"
PROD_KB = Path(os.environ.get("NIKA_CHECKOUT", Path(__file__).resolve().parents[2])) / "src/nika/audit/kb_data/issues"
CACHE = C.ROOT / "cache" / "legacy_map"
MODEL = "openai/gpt-6-luna"
_JSON = re.compile(r"\{.*\}", re.S)


def _system() -> str:
    src = (OLD / "map_issues.py").read_text()
    template = (
        src.split('SYSTEM = """\\\n', 1)[1].split('"""', 1)[0].replace("\\\n", "")
    )
    refs = yaml.safe_load((OLD / "reference_issues.yaml").read_text())
    issue_refs = yaml.safe_load((OLD / "issue_refs.yaml").read_text())
    summary: dict[str, str] = {}
    for issue_id, ids in issue_refs.items():
        path = PROD_KB / f"{issue_id}.yaml"
        if path.is_file():
            data = yaml.safe_load(path.read_text())
            for ref in ids:
                summary.setdefault(
                    ref, " ".join(str(data.get("summary", "")).split())[:300]
                )
    lines = []
    for r in refs:
        line = f"- {r['id']} [{r['class']}] {r['title']}"
        if summary.get(r["id"]):
            line += f" — {summary[r['id']]}"
        lines.append(line)
    return template.format(references="\n".join(lines)), {r["id"] for r in refs}


def _issue_text(data: dict) -> str:
    keep = {
        k: data.get(k)
        for k in ("id", "class", "title", "summary", "scope", "detect", "evidence")
        if data.get(k)
    }
    keep["sources"] = ((data.get("provenance") or {}).get("refs") or [])[:5]
    return yaml.safe_dump(keep, sort_keys=False, allow_unicode=True, width=100)[:6000]


def records(arm_dir: Path) -> dict[str, str]:
    """Every record kept in the final knowledge base of any finished step."""
    out = {}
    for step in sorted(arm_dir.glob("[0-9][0-9]_*")):
        if not (step / "done.json").exists():
            continue
        for f in (step / "review" / "kb" / "issues").glob("*.yaml"):
            if f.stem not in out:
                out[f.stem] = _issue_text(yaml.safe_load(f.read_text()) or {})
    return out


def map_one(system: str, valid: set[str], text: str) -> list[str] | None:
    key = hashlib.sha256(json.dumps([system, text, MODEL]).encode()).hexdigest()
    f = CACHE / key[:2] / f"{key}.json"
    if f.exists():
        return json.loads(f.read_text())["refs"]
    env = C.llm_env(MODEL)
    body = {
        "model": env["NIKA_AUDIT_LLM_MODEL"],
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": text},
        ],
        "reasoning_effort": "medium",
        "max_completion_tokens": 4000,
    }
    for attempt in range(6):
        try:
            r = httpx.post(
                env["NIKA_AUDIT_LLM_URL"] + "/chat/completions",
                headers={"Authorization": f"Bearer {env['NIKA_AUDIT_LLM_KEY']}"},
                json=body,
                timeout=180,
            )
            r.raise_for_status()
            m = _JSON.search(r.json()["choices"][0]["message"]["content"] or "")
            data = json.loads(m.group(0)) if m else {}
            refs = data.get("refs")
            if isinstance(refs, list) and all(
                isinstance(x, str) and x in valid for x in refs
            ):
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(
                    json.dumps(
                        {"refs": sorted(set(refs)), "reason": data.get("reason", "")}
                    )
                )
                return sorted(set(refs))
        except (httpx.HTTPError, json.JSONDecodeError, KeyError):
            import time

            time.sleep(2**attempt)
    return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bench", default="nika-0.2.0-planted-t01")
    ap.add_argument("--arm", required=True)
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    system, valid = _system()
    recs = records(C.RUNS / a.bench / a.arm / f"s{a.seed}")
    with ThreadPoolExecutor(8) as ex:
        mapped = dict(
            zip(recs, ex.map(lambda t: map_one(system, valid, t), recs.values()))
        )
    found = set().union(*[set(v) for v in mapped.values() if v])
    failed = sum(v is None for v in mapped.values())
    out = {
        "arm": a.arm,
        "seed": a.seed,
        "records": len(recs),
        "failed": failed,
        "recalled": len(found),
        "of": len(valid),
        "refs": sorted(found),
    }
    C.write_json(C.RESULTS / a.bench / f"legacy_{a.arm}_s{a.seed}.json", out)
    print(
        json.dumps(
            {k: out[k] for k in ("arm", "seed", "records", "failed", "recalled", "of")}
        )
    )


if __name__ == "__main__":
    main()
