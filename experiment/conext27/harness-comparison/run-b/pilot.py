"""Run one healthy WP5 pilot with isolated bearer credentials and a spend gate."""

import csv
import os
import secrets
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

root = Path(__file__).resolve().parent
workspace = root.parent
engine = workspace / "engine-b"
python = "nika/.venv/bin/python"
services = workspace / ".venv-litellm/bin"
arm = sys.argv[1]
assert arm in {"claude", "react"}
task = sys.argv[2] if len(sys.argv) > 2 else "enterprise_branch__healthy__m__t01"
suffix = sys.argv[3] if len(sys.argv) > 3 else ""
if suffix in {"-sweep128k", "-sweep128k-lab-retry1"}:
    with (workspace / "run-b-cohort.csv").open() as cohort:
        allowed = {row["case_key"] + "__t01" for row in csv.DictReader(cohort)
                   if row["status"] == "included"}
    assert len(allowed) == 77 and task in allowed
    result = workspace / "results" / f"gpt61-{arm}{suffix}" / task
else:
    assert task in {"enterprise_branch__healthy__m__t01", "p4_dc_gateway__healthy__m__t01"}
    assert suffix in {"", "-attempt2", "-confirm128k"}
    result = workspace / "results" / f"gpt61-{arm}-pilot{'' if task.startswith('enterprise_branch') else '-p4'}{suffix}"
assert not result.exists()
result.mkdir(parents=True)
key = os.environ.pop("OPENAI_API_KEY")
assert key
meter_port = 19175 if arm == "claude" else 19165
meter_base = f"http://127.0.0.1:{meter_port}/v1"
meter_key = "sk-" + secrets.token_hex(24)
bridge_key = "sk-" + secrets.token_hex(24)
base_env = {k: v for k, v in os.environ.items() if k not in {
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "CODEX_API_KEY",
}}
base_env.update(PYTHONUNBUFFERED="1", PYTHONPATH=str(engine / "src"))


def wait_for(process, url):
    for _ in range(120):
        if process.poll() is not None:
            raise RuntimeError("A pilot service went offline")
        try:
            with urlopen(url, timeout=1):
                return
        except HTTPError as exc:
            if exc.code in {401, 404, 405}:
                return
        except (URLError, TimeoutError):
            pass
        time.sleep(0.5)
    raise RuntimeError("A pilot service did not become ready")


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


with ExitStack() as stack:
    meter_log = stack.enter_context((result / "meter.log").open("w"))
    meter = subprocess.Popen([str(services / "python"), str(root / "meter.py"), f"{arm}:{task}{suffix}"],
                             env=dict(base_env, OPENAI_API_KEY=key, WP5_METER_KEY=meter_key,
                                      WP5_METER_PORT=str(meter_port)),
                             stdout=meter_log, stderr=subprocess.STDOUT)
    stack.callback(stop, meter)
    wait_for(meter, f"http://127.0.0.1:{meter_port}/health")
    if arm == "claude":
        bridge_log = stack.enter_context((result / "bridge.log").open("w"))
        bridge = subprocess.Popen([str(services / "litellm"), "--config", str(root / "litellm.yaml"),
                                   "--host", "127.0.0.1", "--port", "19166"],
                                  env=dict(base_env, WP5_BRIDGE_KEY=bridge_key, WP5_METER_KEY=meter_key,
                                           WP5_METER_BASE=meter_base,
                                           LITELLM_LOCAL_MODEL_COST_MAP="True"),
                                  stdout=bridge_log, stderr=subprocess.STDOUT)
        stack.callback(stop, bridge)
        wait_for(bridge, "http://127.0.0.1:19166/health/liveliness")
        env = dict(base_env, NIKA_CUSTOM_BASE_URL="http://127.0.0.1:19166/v1", NIKA_CUSTOM_API_KEY=bridge_key)
        entry = ["-c", "from nika.cli.main import main; main()"]
    else:
        env = dict(base_env, OPENAI_BASE_URL=meter_base, OPENAI_API_KEY=meter_key)
        entry = [str(root / "react_responses.py")]

    args = [python, *entry, "benchmark", "run", "--release", "0.2.0", "--split", "test",
            "--task-id", task, "--run-config", str(root / f"{arm}.yaml"),
            "--case-timeout", "2400", "--batch-size", "1", "--heavy-batch-size", "1",
            "--retry-passes", "0", "--yes", "--result_dir", str(result / "benchmark")]
    (result / "provenance.txt").write_text(
        "host=host-a\nengine=5096d23a3b79cd0d425d65ef1ebcb647ac2e8918\n"
        "release=0.2.0 test revision B\nauth=OpenAI Platform API via WP5 usage meter\n"
        "output_cap=128000 Responses max_output_tokens\n"
        "nika_umask=0022\n"
        f"command={args!r}\n")
    with (result / "console.log").open("w") as console:
        # Kathara copies lab files into the container root with these mode bits.
        status = subprocess.run(args, cwd=engine, env=env, stdout=console,
                                stderr=subprocess.STDOUT, umask=0o022)
    sys.exit(status.returncode)
