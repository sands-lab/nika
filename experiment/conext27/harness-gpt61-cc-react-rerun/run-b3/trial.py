"""Run one Run B3 slot (GPT-6.1-Sol, Claude Code or ReAct) with a per-lane meter and bridge.

Same engine, release, run configs, output cap and meter logic as Run B (wp5/run-b/pilot.py);
ports, result paths and the spend ledger are per lane and per host.
"""

import csv
import os
import secrets
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

root = Path(__file__).resolve().parent
host = socket.gethostname()
HOSTS = {
    "host-a": dict(engine="runs/wp5/engine-b", python="nika/.venv/bin/python",
                   services="runs/wp5/.venv-litellm/bin"),
    "host-b": dict(engine=os.path.expanduser("~/wp5-b3/engine-b"),
                      python=os.path.expanduser("~/wp5-b3/.venv/bin/python"),
                      services=os.path.expanduser("~/wp5-b3/.venv/bin")),
}
cfg = HOSTS[host]
engine = Path(cfg["engine"])
python = cfg["python"]
services = Path(cfg["services"])
ENGINE_COMMIT = "5096d23a3b79cd0d425d65ef1ebcb647ac2e8918"

arm, task, attempt, lane = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
assert arm in {"claude", "react"} and attempt in {f"a{i}" for i in range(6)} and 0 <= lane < 16
with (root / "slot-plan.csv").open() as plan:
    allowed = {(r["arm"], f"{r['case_key']}__t{int(r['trial_index']):02d}")
               for r in csv.DictReader(plan) if r["host"] == host}
assert (arm, task) in allowed, f"{arm}:{task} is not planned for {host}"
assert subprocess.run(["git", "-C", str(engine), "rev-parse", "HEAD"], capture_output=True,
                      text=True, check=True).stdout.strip() == ENGINE_COMMIT
assert not subprocess.run(["git", "-C", str(engine), "status", "--porcelain", "--untracked-files=no"],
                          capture_output=True, text=True, check=True).stdout.strip()

result = root / "results" / f"gpt61-{arm}-b3" / (task if attempt == "a0" else f"{task}__retry{attempt[1]}")
assert not result.exists(), result
result.mkdir(parents=True)
key = os.environ.pop("OPENAI_API_KEY")
assert key
meter_port = 19300 + 10 * lane
bridge_port = meter_port + 1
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
            raise RuntimeError("A trial service went offline")
        try:
            with urlopen(url, timeout=1):
                return
        except HTTPError as exc:
            if exc.code in {401, 404, 405}:
                return
        except (URLError, TimeoutError, ConnectionError):
            pass
        time.sleep(0.5)
    raise RuntimeError("A trial service did not become ready")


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
    meter = subprocess.Popen([str(services / "python"), str(root / "meter.py"), f"{arm}:{task}:{attempt}"],
                             env=dict(base_env, OPENAI_API_KEY=key, WP5_METER_KEY=meter_key,
                                      WP5_METER_PORT=str(meter_port)),
                             stdout=meter_log, stderr=subprocess.STDOUT)
    stack.callback(stop, meter)
    wait_for(meter, f"http://127.0.0.1:{meter_port}/health")
    if arm == "claude":
        run_config = result / "claude.yaml"
        run_config.write_text((root / "claude.yaml").read_text().replace(
            "http://127.0.0.1:19166/v1", f"http://127.0.0.1:{bridge_port}/v1"))
        bridge_log = stack.enter_context((result / "bridge.log").open("w"))
        bridge = subprocess.Popen([str(services / "litellm"), "--config", str(root / "litellm.yaml"),
                                   "--host", "127.0.0.1", "--port", str(bridge_port)],
                                  env=dict(base_env, WP5_BRIDGE_KEY=bridge_key, WP5_METER_KEY=meter_key,
                                           WP5_METER_BASE=meter_base,
                                           LITELLM_LOCAL_MODEL_COST_MAP="True"),
                                  stdout=bridge_log, stderr=subprocess.STDOUT)
        stack.callback(stop, bridge)
        wait_for(bridge, f"http://127.0.0.1:{bridge_port}/health/liveliness")
        env = dict(base_env, NIKA_CUSTOM_BASE_URL=f"http://127.0.0.1:{bridge_port}/v1",
                   NIKA_CUSTOM_API_KEY=bridge_key)
        entry = ["-c", "from nika.cli.main import main; main()"]
    else:
        run_config = root / "react.yaml"
        env = dict(base_env, OPENAI_BASE_URL=meter_base, OPENAI_API_KEY=meter_key)
        entry = [str(root / "react_responses.py")]

    args = [python, *entry, "benchmark", "run", "--release", "0.2.0", "--split", "test",
            "--task-id", task, "--run-config", str(run_config),
            "--case-timeout", "2400", "--batch-size", "1", "--heavy-batch-size", "1",
            "--retry-passes", "0", "--yes", "--result_dir", str(result / "benchmark")]
    (result / "provenance.txt").write_text(
        f"host={host}\nlane={lane}\nattempt={attempt}\nengine={ENGINE_COMMIT}\n"
        "release=0.2.0 test revision B\nauth=OpenAI Platform API via WP5 usage meter\n"
        "output_cap=128000 Responses max_output_tokens\nnika_umask=0022\n"
        f"start_utc={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
        f"command={args!r}\n")
    with (result / "console.log").open("w") as console:
        status = subprocess.run(args, cwd=engine, env=env, stdout=console,
                                stderr=subprocess.STDOUT, umask=0o022)
    with (result / "provenance.txt").open("a") as out:
        out.write(f"end_utc={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\nexit={status.returncode}\n")
    sys.exit(status.returncode)
