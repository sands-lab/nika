"""Generate configuration text through subscription CLIs or direct APIs."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

MODELS = {
    "opus": ("claude-opus-5-5", "ANTHROPIC", "https://api.anthropic.com"),
    "gpt": ("gpt-6.1-sol", "OPENAI", "https://api.openai.com/v1"),
}


def generate(system, prompt, previous=(), *, mode="subscription", max_tokens=32768):
    if mode == "subscription":
        return generate_subscription(system, prompt, previous)
    return generate_api(system, prompt, previous, max_tokens)


def generate_api(system, prompt, previous, max_tokens):
    model, provider, default_url = MODELS[system]
    key = os.environ.get(f"{provider}_API_KEY")
    if not key:
        raise RuntimeError(f"{provider}_API_KEY is missing")
    base_url = os.environ.get(f"{provider}_BASE_URL") or default_url
    messages = [*previous, {"role": "user", "content": prompt}]
    if provider == "ANTHROPIC":
        api_kind = "Anthropic Messages"
        path = "messages" if base_url.rstrip("/").endswith("/v1") else "v1/messages"
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        payload = {"model": model, "messages": messages, "max_tokens": max_tokens}
    else:
        api_kind = "OpenAI Responses"
        path = "responses"
        headers = {"Authorization": f"Bearer {key}"}
        payload = {"model": model, "input": messages, "max_output_tokens": max_tokens}
    try:
        response = httpx.post(
            f"{base_url.rstrip('/')}/{path}", headers=headers, json=payload, timeout=900
        )
    except httpx.HTTPError as exc:
        raise RuntimeError(f"{api_kind}: {type(exc).__name__}") from None
    if not response.is_success:
        raise RuntimeError(f"{api_kind}: HTTP {response.status_code} for {model}")
    receipt = response.json()
    if provider == "ANTHROPIC":
        blocks = receipt["content"]
    else:
        blocks = [
            block
            for item in receipt["output"]
            if item.get("type") == "message"
            for block in item["content"]
        ]
    return "".join(
        block["text"] for block in blocks if block["type"] in {"text", "output_text"}
    ), receipt


def generate_subscription(system, prompt, previous):
    model = MODELS[system][0]
    cli = "claude" if system == "opus" else "codex"
    binary = shutil.which(cli) or str(Path.home() / ".local" / "bin" / cli)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("ANTHROPIC_", "OPENAI_", "CODEX_"))
        and key not in {"CLAUDECODE", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR"}
    }
    if previous:
        prompt = json.dumps([*previous, {"role": "user", "content": prompt}])
    with TemporaryDirectory(prefix="nika-rq1-cli-") as work:
        workspace = Path(work) / "input"
        workspace.mkdir()
        answer = Path(work) / "answer.json"
        if cli == "claude":
            cmd = [
                binary,
                "--print",
                "--model",
                model,
                "--tools",
                "",
                "--strict-mcp-config",
                "--setting-sources",
                "",
                "--no-session-persistence",
                "--max-turns",
                "1",
                "--system-prompt",
                "Return only the requested JSON. Use no tools.",
            ]
        else:
            codex_home = Path(work) / "codex"
            codex_home.mkdir(mode=0o700)
            for name in ("auth.json", "config.toml"):
                source = Path.home() / ".codex" / name
                if not source.is_file():
                    raise RuntimeError(f"Codex subscription requires ~/.codex/{name}")
                target = codex_home / name
                target.touch(mode=0o600)
                shutil.copyfile(source, target)
            env["CODEX_HOME"] = str(codex_home)
            cmd = [
                binary,
                "-a",
                "never",
                "exec",
                "--model",
                model,
                "--sandbox",
                "read-only",
                "--skip-git-repo-check",
                "--ephemeral",
                "--ignore-user-config",
                "--ignore-rules",
                "--disable",
                "shell_tool",
                "--disable",
                "unified_exec",
                "--disable",
                "apps",
                "--disable",
                "plugins",
                "--disable",
                "hooks",
                "-c",
                'cli_auth_credentials_store="file"',
                "-c",
                'forced_login_method="chatgpt"',
                "-c",
                'web_search="disabled"',
                "-c",
                'developer_instructions="Return only the requested JSON. Use no tools."',
                "--output-last-message",
                str(answer),
                "-",
            ]
        try:
            result = subprocess.run(
                cmd,
                input=prompt,
                text=True,
                capture_output=True,
                check=False,
                cwd=workspace,
                env=env,
                timeout=900,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"{cli}: {type(exc).__name__}") from None
        if result.returncode:
            # CLI diagnostics may contain account data or request headers.
            diagnostics = (result.stderr + result.stdout).lower()
            reasons = (
                (("429", "rate limit", "usage limit"), "subscription rate limit"),
                (
                    ("401", "unauthorized", "not logged in", "login required"),
                    "authentication rejected",
                ),
                (
                    (
                        "read-only file system",
                        "permission denied",
                        "operation not permitted",
                    ),
                    "local filesystem or sandbox permission",
                ),
                (
                    ("could not resolve", "connection refused", "dns error"),
                    "network error",
                ),
                (("unexpected argument", "unknown option"), "unsupported CLI option"),
                (("not supported", "model not found"), "unsupported model or option"),
            )
            reason = next(
                (
                    label
                    for terms, label in reasons
                    if any(term in diagnostics for term in terms)
                ),
                "provider or CLI error",
            )
            raise RuntimeError(
                f"{cli} exited {result.returncode} for {model} ({reason})"
            )
        if cli == "codex" and not answer.is_file():
            raise RuntimeError(f"{cli} returned no final message for {model}")
        response = answer.read_text() if cli == "codex" else result.stdout
    return response, {"mode": "subscription", "cli": cli, "model": model}


def preflight(mode="subscription"):
    failures = []
    for system, (model, _, _) in MODELS.items():
        try:
            answer, _ = generate(
                system,
                'Reply with exactly this JSON object: {"echo":"ok"}',
                mode=mode,
                max_tokens=128,
            )
            if json.loads(answer) != {"echo": "ok"}:
                raise ValueError
        except ValueError:
            failures.append(f"{model} returned an invalid JSON echo")
        except RuntimeError as exc:
            failures.append(str(exc))
        else:
            print(f"{model}: JSON echo passed", flush=True)
    if failures:
        raise RuntimeError(". ".join(failures))
