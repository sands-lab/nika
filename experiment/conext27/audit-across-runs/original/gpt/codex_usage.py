#!/usr/bin/env python3
"""Run one codex exec call; print the final message; append token usage to $CODEX_USAGE_LOG."""

import json
import os
import subprocess
import sys
import time

prompt = sys.stdin.read()
stage = os.environ.get("AUDIT_STAGE", "unknown")
if stage == "prepare":
    stage = "scan" if "You audit one recorded run" in prompt else "adjudicate"
t = time.time()
p = subprocess.run(
    [
        "codex",
        "exec",
        "--ephemeral",
        "--skip-git-repo-check",
        "-s",
        "read-only",
        "-c",
        "mcp_servers.nika-memory.enabled=false",
        "-m",
        "gpt-6.1-sol",
        "-c",
        "model_reasoning_effort=" + os.environ.get("PILOT_EFFORT", "high"),
        "--json",
        "-",
    ],
    input=prompt,
    capture_output=True,
    text=True,
)
msg, usage = "", {}
for line in p.stdout.splitlines():
    try:
        e = json.loads(line)
    except ValueError:
        continue
    if e.get("type") == "item.completed" and e["item"].get("type") == "agent_message":
        msg = e["item"]["text"]
    if e.get("type") == "turn.completed":
        usage = e.get("usage", {})
with open(os.environ["CODEX_USAGE_LOG"], "a") as f:
    f.write(
        json.dumps(
            {
                "sec": round(time.time() - t, 1),
                "prompt_chars": len(prompt),
                "rc": p.returncode,
                "stage": stage,
                "submission": os.environ.get("AUDIT_SUBMISSION", ""),
                "step": os.environ.get("AUDIT_STEP", ""),
                "model": "gpt-6.1-sol",
                "effort": os.environ.get("PILOT_EFFORT"),
                "started": t,
                "finished": time.time(),
                **usage,
            }
        )
        + "\n"
    )
if p.returncode or not msg:
    sys.stderr.write(p.stderr[-300:])
    sys.exit(p.returncode or 1)
print(msg)
