"""Sent as source to the engine's Python interpreter by EngineContainer."""

import inspect
import json
import os
import pwd
import signal
import sys
import threading
import time
from contextlib import ExitStack, redirect_stdout


def _watch_frontend(released: threading.Event) -> None:
    # The frontend holds the input pipe open while waiting for us. Docker
    # keeps exec processes running even after the attaching client exits.
    if os.read(0, 1) == b"1":
        released.set()
        os.read(0, 1)
    os.kill(os.getpid(), signal.SIGINT)
    time.sleep(3)
    os._exit(130)


def _run(request: dict, released: threading.Event) -> dict | None:
    # This script runs inside pinned release engine containers (e.g. 0.1.0/0.2.0),
    # so keep imports on their historical module paths (nika.benchmark_engine.protocol).
    from nika.benchmark_engine import use_engine
    from nika.benchmark_engine.client import EngineClient
    from nika.benchmark_engine.protocol import AgentAccess, EngineError
    from nika.run_config.loader import set_run_config
    from nika.run_config.schema import RunConfig
    from nika.workflows.agent.run import start_agent
    from nika.workflows.benchmark.outcomes import is_endpoint_exception

    token = request.pop("token")
    attempt = request.pop("attempt", None)
    sid = request["session_id"]

    class OracleClient(EngineClient):
        # Published clients rebuild gateway handles without the agent ID.
        # This worker serves exactly the trial delegated over stdin.
        def _call(self, operation, payload, **kwargs):
            if attempt and payload.get("handle", {}).get("session_id") == sid:
                payload = {**payload, "attempt": attempt}
            return super()._call(operation, payload, **kwargs)

    try:
        base_url = request.pop("base_url")
        version = request.pop("api_version", 1)
        if "api_version" in inspect.signature(EngineClient).parameters:
            client = OracleClient(base_url, token=token, api_version=version)
        elif version == 1:
            client = OracleClient(base_url, token=token)
        else:
            raise ValueError(f"Historical Oracle client cannot use API v{version}")
        set_run_config(RunConfig.model_validate(request.pop("config")))
        if request["access"] is not None:
            request["access"] = AgentAccess.model_validate(request["access"])
        with use_engine(client), ExitStack() as stack:
            if schedule := request.pop("schedule"):
                from nika.benchmark_engine.protocol import TrialHandle
                from nika.benchmark_engine.schedule import EngineSessionScheduler

                observer = EngineSessionScheduler(
                    client, TrialHandle.model_validate(schedule)
                )
                observer.prepare()
                stack.callback(observer.close)

                def ready() -> None:
                    print("ready", file=sys.__stdout__, flush=True)
                    released.wait()

                request["diagnosis_ready"] = ready
            start_agent("oracle", **request)
    except Exception as exc:  # noqa: BLE001 - serialize worker failure for parent
        outcome = None
        if isinstance(exc, EngineError):
            outcome = exc.outcome
        elif is_endpoint_exception(exc):
            outcome = "endpoint_failed"
        return {
            "error_type": type(exc).__name__,
            "message": str(exc).replace(token, "[redacted]"),
            "outcome": outcome,
        }
    return None


if __name__ == "__main__":
    account = pwd.getpwuid(os.getuid())
    os.environ.update(HOME=account.pw_dir, USER=account.pw_name)
    request = json.loads(sys.stdin.readline())
    released = threading.Event()
    threading.Thread(target=_watch_frontend, args=(released,), daemon=True).start()
    # Reserve stdout for the result. Agent output and logs go to stderr.
    with redirect_stdout(sys.stderr):
        failure = _run(request, released)
    print(json.dumps(failure))
