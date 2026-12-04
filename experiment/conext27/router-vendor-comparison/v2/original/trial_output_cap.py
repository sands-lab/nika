"""Identify Qwen trials whose last diagnosis calls hit the output cap."""

import json
from collections import deque
from pathlib import Path


def stopped_at_output_cap(call: dict) -> bool:
    if (
        call.get("phase") != "diagnosis"
        or call.get("status") != 200
        or (call.get("request") or {}).get("max_tokens") != 8192
        or (call.get("usage") or {}).get("output_tokens") != 8192
    ):
        return False
    response = call.get("response")
    if not isinstance(response, str):
        return False
    frames = [
        json.loads(payload)
        for line in response.splitlines()
        if line.startswith("data:")
        and (payload := line[5:].strip())
        and payload != "[DONE]"
    ]
    return (
        any(frame.get("type") == "message_stop" for frame in frames)
        and not any(frame.get("type") == "error" for frame in frames)
        and any(
            frame.get("type") == "message_delta"
            and (frame.get("delta") or {}).get("stop_reason") == "max_tokens"
            for frame in frames
        )
    )


def qwen_output_cap_failure(trial: Path) -> bool:
    try:
        run = json.loads((trial / "run.json").read_text())
        if (
            run.get("outcome") != "endpoint_failed"
            or run.get("score_status") != "no_submission"
            or (trial / "submission.json").exists()
        ):
            return False
        with (trial / "model_calls.jsonl").open() as stream:
            final_calls = deque((line for line in stream if line.strip()), maxlen=4)
        return len(final_calls) == 4 and all(
            stopped_at_output_cap(json.loads(line)) for line in final_calls
        )
    except (OSError, ValueError):
        return False
