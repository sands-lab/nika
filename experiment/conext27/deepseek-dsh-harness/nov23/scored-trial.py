import json
import os
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from dotenv.parser import parse_stream

root = Path.cwd().parent
harness, case = sys.argv[1:3]
round_number = int(sys.argv[3]) if len(sys.argv) == 4 else 1
assert round_number in {1, 2, 3}
case, retry_flag, attempt = case.partition("@")
assert (not retry_flag) or attempt == "retry1"
assert harness in {"byo.langgraph", "cli.claude", "cli.dsh"}
assert round_number == 1 or harness == "byo.langgraph"
trial = f"{case}__t{round_number:02d}"
artifact_case = case if round_number == 1 else trial
artifact_case += "@retry1" if retry_flag else ""
import csv
import socket
import yaml

with (root / "live-cohort.csv").open() as f:
    allowed = {row["task_id"]: row for row in csv.DictReader(f)}
assert len(allowed) == 77 and case in allowed, "Case is outside the approved live cohort"
if harness == "cli.dsh":
    with (root / "dsh-cohort.csv").open() as file:
        dsh_cases = {row["task_id"] for row in csv.DictReader(file)}
    assert len(dsh_cases) == 45 and case in dsh_cases and not retry_flag
host = socket.gethostname()
model = "deepseek/deepseek-v4-pro-0813"
max_tokens = 8192 if harness == "cli.claude" else 32768
reasoning_effort = "none" if harness == "cli.dsh" else "medium"
run = root / "results" / "deepseek-v4-pro-0813" / harness / artifact_case
assert not run.exists(), "Existing trial is preserved"
prefix = f"{harness}-{artifact_case}"
log = root / "logs" / (prefix + ".log")
receipts = root / "logs" / (prefix + "-meter.jsonl")
config = yaml.safe_load(Path("config/nika.yaml").read_text())
config["agent"].update(type=harness, provider="custom", model=model,
    base_url="https://openrouter.ai/api/v1", max_steps=100, max_tokens=max_tokens,
    timeout_sec=14400)
config["agent"].pop("reasoning_effort", None)
if harness == "cli.dsh":
    config["agent"]["reasoning_effort"] = reasoning_effort
config["benchmark"].update(case_timeout_sec=15000, batch_size=1, heavy_batch_size=1,
    retry_passes=0)
config_path = root / "logs" / f"{prefix}-config.yaml"
config_path.write_text(yaml.safe_dump(config, sort_keys=False))

if host == "host-b":
    with (Path.home() / "nika" / ".env").open() as stream:
        key = next((entry.value for entry in parse_stream(stream)
                    if entry.key == "NIKA_CUSTOM_API_KEY"), None)
else:
    key = Path(os.environ["OPENROUTER_KEY_FILE"]).expanduser().read_text().strip()
assert key and not key.isspace(), "Missing OpenRouter key in approved file"

def api(path):
    request = Request("https://openrouter.ai/api/v1/" + path,
                      headers={"Authorization": "Bearer " + key})
    with urlopen(request, timeout=12) as response:
        return json.load(response, parse_float=Decimal)["data"]

def write(entry):
    with receipts.open("a") as file:
        file.write(json.dumps(entry, default=str) + "\n")

def payloads(response):
    if isinstance(response, dict):
        return [response]
    if isinstance(response, str):
        return [json.loads(line[6:], parse_float=Decimal)
                for line in response.splitlines()
                if line.startswith("data: {")]
    return []

def settle(entry, final):
    records = list(payloads(entry["response"]))
    records.extend(event["message"] for event in list(records)
                   if isinstance(event.get("message"), dict))
    costs = [event["usage"]["cost"] for event in records
             if isinstance(event.get("usage"), dict)
             and event["usage"].get("cost") is not None]
    ids = list(dict.fromkeys(event["id"] for event in records
                             if isinstance(event.get("id"), str)))
    cost = Decimal(str(costs[-1])) if costs else None
    provider = next((event.get("provider") for event in records if event.get("provider")), None)
    receipt = None
    if ids and (cost is None or provider is None):
        try:
            receipt = api("generation?" + urlencode({"id": ids[0]}))
        except Exception:
            if not final and cost is None:
                return None
    if receipt:
        provider = provider or receipt.get("provider_name")
        if cost is None and receipt.get("total_cost") is not None:
            cost = Decimal(str(receipt["total_cost"]))
    return {"seq": entry["seq"], "phase": entry["phase"], "status": entry["status"],
            "generation_id": ids[0] if ids else None, "provider": provider,
            "model": ((receipt or {}).get("model") or next(
                (event.get("model") for event in records if event.get("model")), None)),
            "usage": entry.get("usage"), "cost_usd": cost,
            "cost_source": "usage.cost" if costs else "generation" if cost is not None else "unknown"}

before = Decimal(str(api("key")["usage"]))
write({"event": "key_before", "usage_usd": before})
cutoff = Decimal("191.60") if round_number > 1 else Decimal("181.60")
if before >= cutoff:
    print(json.dumps({"outcome": "budget_stop", "key_usage_usd": str(before)}))
    sys.exit(0)
def available_kib():
    return int(next(line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines()
                    if line.startswith("MemAvailable:")))

row = allowed[case]
if host in {"host-c", "host-d"}:
    assert row["backend"] != "containerlab" and row["topo_size"] != "l"
    assert row["scenario"] not in {"k8s_lab", "llmd_lab"}
    if host == "host-c":
        assert row["topo_size"] == "s" and row["scenario"] in {"dc_clos", "enterprise_branch"}
    else:
        assert row["topo_size"] in {"s", "m"} or row["backend"] == "kathara"
floor = 20.25 if host == "host-c" else 20
if harness == "cli.dsh":
    floor = 22
if host in {"host-b", "host-a"}:
    if row["backend"] == "containerlab":
        floor = 35
    elif row["topo_size"] == "l":
        scenario = row["scenario"]
        floor = 35
        if host == "host-a" and scenario in {"enterprise_branch","p4_dc_fabric","p4_dc_gateway","sdn_l3_clos"}:
            floor = 25
        elif host == "host-b" and scenario == "enterprise_branch":
            floor = 22
        elif host == "host-b" and scenario in {"p4_dc_gateway","sdn_l3_clos","isp_germany50"}:
            floor = 24

if round_number > 1 and host == "host-b":
    memory_policy = root / "followup-memory-reserves.json"
    if memory_policy.is_file():
        repeat_case = json.loads(memory_policy.read_text()).get(host, {}).get(case)
        if repeat_case is not None:
            floor = 16 + repeat_case["reserve_gib"]

ram = available_kib()
if ram < floor * 1048576:
    print(json.dumps({"outcome": "capacity_stop", "memory_kib": ram}))
    sys.exit(0)
min_ram = ram
env = {**os.environ, "NIKA_CUSTOM_API_KEY": key}
command = ["nika", "benchmark", "run", "--release", "0.2.0", "--split", "test",
           "--task-id", trial, "--run-config", str(config_path),
           "--result_dir", str(run), "--yes"]
if harness == "cli.dsh":
    command[:0] = ["uv", "run"]
started = time.monotonic()
pending = {}
offsets = {}
last_diagnosis_response = None
last_generation = None
reported = []
with log.open("x") as output:
    process = subprocess.Popen(command, env=env, stdout=output, stderr=subprocess.STDOUT)
    while True:
        min_ram = min(min_ram, available_kib())
        done = process.poll() is not None
        for path in run.rglob("model_calls.jsonl"):
            with path.open("rb") as trace:
                trace.seek(offsets.get(path, 0))
                while line := trace.readline():
                    if not line.endswith(b"\n"):
                        break
                    offsets[path] = trace.tell()
                    entry = json.loads(line, parse_float=Decimal)
                    if entry["llm_request"]:
                        last_generation = entry
                        pending[path, entry["seq"]] = entry
                        if entry["phase"] == "diagnosis":
                            last_diagnosis_response = entry
        for identity, entry in list(pending.items()):
            item = settle(entry, final=done)
            if item is None:
                continue
            reported.append(item)
            cost = sum(item["cost_usd"] or Decimal(0) for item in reported)
            write({**item, "trial_running_cost_usd": cost})
            del pending[identity]
        if done:
            break
        time.sleep(3)

total = sum(item["cost_usd"] or Decimal(0) for item in reported)
for attempt in range(13):
    after = Decimal(str(api("key")["usage"]))
    if after-before+Decimal("0.001") >= total:
        break
    if attempt < 12:
        time.sleep(10)
unknown = sum(item["cost_usd"] is None for item in reported)
write({"event": "key_after", "usage_usd": after, "delta_usd": after-before,
       "known_cost_usd": total, "unknown_requests": unknown,
       "request_count": len(reported), "runner_exit": process.returncode})
trial_dir = run / "trials" / trial
trial_path = trial_dir / "run.json"
identity_path = run / "run.json"
metrics_path = trial_dir / "eval_metrics.json"
outcome = json.loads(trial_path.read_text()).get("outcome", "missing") if trial_path.is_file() else "missing"
identity = json.loads(identity_path.read_text()) if identity_path.is_file() else {}
metrics = json.loads(metrics_path.read_text()) if metrics_path.is_file() else {}
budget_ok = not unknown and (after-before+Decimal("0.01") >= total)
checked_config = (identity.get("max_steps"), identity.get("max_tokens"),
                  identity.get("agent_timeout_sec"), identity.get("case_timeout_sec"),
                  identity.get("reasoning_effort"), identity.get("agent_type"),
                  identity.get("model"), identity.get("split"), identity.get("nika_git_commit")) == (
    100, max_tokens, 14400, 15000, reasoning_effort, harness, model, "test",
    "543fcae713ea58f3c3021ac6a5f74333a180cad1",
)
model_receipt_ids = {model, None}
if round_number > 1:
    model_receipt_ids.add("deepseek/deepseek-v4-pro-20260813")
generation_ok = reported and all(item["model"] in model_receipt_ids for item in reported)
output_cap_failed = False
if harness == "cli.dsh" or round_number > 1:
    final_response = (last_diagnosis_response if harness == "cli.dsh" else last_generation) or {}
    no_report = not (trial_dir / "submission.json").is_file()
    if harness == "cli.dsh":
        no_report |= "empty_report" in metrics.get("validity_flags", [])
    usage = final_response.get("usage") or {}
    if (no_report and final_response.get("status") == 200
            and usage.get("output_tokens") == usage.get("reasoning_tokens") == max_tokens):
        output_cap_failed = any(
            choice.get("finish_reason") == "length"
            for event in payloads(final_response["response"]) for choice in event.get("choices", [])
        )
provider_failure = None
if round_number > 1 and outcome == "endpoint_failed":
    response = last_generation or {}
    status = response.get("status", 0)
    errors = [event.get("error") for event in payloads(response.get("response")) if event.get("error")]
    if status == 429:
        provider_failure = "provider_rate_limit"
    elif status >= 500 or any(
        isinstance(error, dict) and (error.get("code") in (429, 500, 502, 503, 504)
                                    or "stream closed" in str(error.get("message", "")).lower())
        for error in errors
    ):
        provider_failure = "provider_failure"
final = dict(outcome=outcome, host=host, harness=harness, case_key=case,
             trial_id=trial, cost_usd=str(total) if not unknown else None,
             known_cost_usd=str(total), unknown_cost_requests=unknown,
             key_reconciled=after-before+Decimal("0.01") >= total,
             key_usage_usd=str(after), elapsed_sec=round(time.monotonic()-started, 1),
             min_memory_kib=min_ram, budget_ok=budget_ok, checked_config=checked_config,
             generation_ok=bool(generation_ok), result_path=str(trial_dir),
             output_cap_failed=output_cap_failed,
             provider_failure=provider_failure,
             rate_limited=any(item["status"] == 429 for item in reported),
             metrics=metrics, providers=sorted({item["provider"] for item in reported if item["provider"]}))
(root / "logs" / (prefix + "-final.json")).write_text(json.dumps(final) + "\n")
print(json.dumps(final))
