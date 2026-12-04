"""Run the subscription CLI with only candidate inputs mounted from the experiment."""

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .providers import MODELS

INSTRUCTIONS = (
    "Read /candidate/prompt.json and follow the network design and vendor requirements. "
    "Write configuration files directly in /candidate/configs, using the output_file names. "
    "The files are the deliverable. The instruction in prompt.json to return a JSON object "
    "is superseded by this file-writing instruction. "
    "On repairs read /candidate/feedback.json and inspect the existing configs. "
    "Keep unchanged files. Use only the candidate inputs. "
    "For a large topology, inspect the JSON inputs in sections and group repeated requirements. "
    "Do not access authentication files, external sources or other directories. "
    "Finish with a short status message."
)


def copy_credential(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination.touch(mode=0o600)
    shutil.copyfile(source, destination)


def cli_command(system, home):
    model = MODELS[system][0]
    cli = "claude" if system == "opus" else "codex"
    binary = Path(shutil.which(cli) or Path.home() / ".local/bin" / cli).resolve(
        strict=True
    )
    if system == "opus":
        copy_credential(
            Path.home() / ".claude/.credentials.json",
            home / ".claude/.credentials.json",
        )
        (home / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True}))
        return binary, [
            "/opt/cli/claude",
            "--print",
            "--model",
            model,
            "--output-format",
            "json",
            "--tools",
            "Read,Write,Edit,Glob,Grep",
            "--permission-mode",
            "acceptEdits",
            "--strict-mcp-config",
            "--setting-sources",
            "",
            "--no-session-persistence",
            "--max-turns",
            "300",
            "--system-prompt",
            INSTRUCTIONS,
        ]
    copy_credential(Path.home() / ".codex/auth.json", home / ".codex/auth.json")
    # The outer mount namespace provides isolation. A nested bwrap is unavailable.
    return binary, [
        "/opt/cli/codex",
        "-a",
        "never",
        "exec",
        "--model",
        model,
        "--sandbox",
        "danger-full-access",
        "--skip-git-repo-check",
        "--ephemeral",
        "--json",
        "--ignore-user-config",
        "--ignore-rules",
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
        "-",
    ]


def sandbox(binary, workspace, home):
    command = [
        "bwrap",
        "--die-with-parent",
        "--new-session",
        "--unshare-user",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--clearenv",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--setenv",
        "HOME",
        "/home/candidate",
        "--setenv",
        "PATH",
        "/usr/bin:/bin",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        "1",
        "--setenv",
        "DISABLE_AUTOUPDATER",
        "1",
    ]
    for path in (
        "/usr",
        "/lib",
        "/lib64",
        "/bin",
        "/etc/ssl",
        "/etc/resolv.conf",
        "/etc/hosts",
        "/etc/nsswitch.conf",
        "/etc/passwd",
        "/etc/group",
    ):
        if Path(path).exists():
            command.extend(("--ro-bind", path, path))
    command.extend(
        (
            "--ro-bind",
            str(binary),
            f"/opt/cli/{binary.name if binary.name == 'codex' else 'claude'}",
        )
    )
    if binary.name == "codex":
        for companion in binary.parent.glob("codex-*-host"):
            command.extend(("--ro-bind", str(companion), f"/opt/cli/{companion.name}"))
    command.extend(
        (
            "--bind",
            str(home),
            "/home/candidate",
            "--ro-bind",
            str(workspace),
            "/candidate",
            "--bind",
            str(workspace / "configs"),
            "/candidate/configs",
            "--chdir",
            "/candidate",
            "--",
        )
    )
    return command


class CandidateFilesError(ValueError):
    def __init__(self, message, configs):
        super().__init__(message)
        self.configs = configs


def collect_configs(directory, expected):
    files = {path.name: path for path in directory.iterdir()}
    missing, unexpected = (
        sorted(expected - files.keys()),
        sorted(files.keys() - expected),
    )
    invalid = [
        name
        for name, path in files.items()
        if name in expected
        and (not stat.S_ISREG((info := path.lstat()).st_mode) or info.st_nlink != 1)
    ]
    configs = {}
    empty = []
    for name in sorted(expected & files.keys() - set(invalid)):
        try:
            config = files[name].read_text()
        except UnicodeError:
            invalid.append(name)
            continue
        if config.strip():
            configs[name.removesuffix(".conf")] = config
        else:
            empty.append(name)
    if missing or unexpected or invalid or empty:
        raise CandidateFilesError(
            f"Candidate files: missing={missing}; unexpected={unexpected}; invalid={invalid}; empty={empty}",
            configs,
        )
    return configs


def classify_error(log):
    return next(
        (
            label
            for terms, label in (
                (
                    ("429", "rate limit", "usage limit", "hit your limit", "quota"),
                    "subscription rate limit",
                ),
                (
                    ("401", "unauthorized", "not logged in", "login required"),
                    "authentication rejected",
                ),
                (
                    (
                        "permission denied",
                        "operation not permitted",
                        "failed to create namespace",
                    ),
                    "sandbox error",
                ),
                (
                    (
                        "could not resolve",
                        "connection refused",
                        "network is unreachable",
                    ),
                    "network error",
                ),
                (("model not found", "not supported"), "unsupported model or option"),
            )
            if any(term in log.lower() for term in terms)
        ),
        "provider or CLI error",
    )


def generate_files(
    system, prompt, expected, *, previous=None, feedback=None, timeout=5400
):
    with TemporaryDirectory(prefix="nika-rq1-v2-cli-") as work:
        inner = Path(work)
        workspace, home = inner / "candidate", inner / "home"
        home.mkdir(mode=0o700)
        config_dir = workspace / "configs"
        config_dir.mkdir(parents=True)
        (workspace / "prompt.json").write_bytes(prompt)
        if feedback is not None:
            (workspace / "feedback.json").write_text(feedback)
        for node, config in (previous or {}).items():
            (config_dir / f"{node}.conf").write_text(config)
        binary, args = cli_command(system, home)
        command = sandbox(binary, workspace, home) + args
        # stdout is a tool transcript. Persist only timings and status metadata.
        try:
            result = subprocess.run(
                command,
                input=INSTRUCTIONS,
                text=True,
                capture_output=True,
                check=False,
                timeout=timeout,
                env={"PATH": os.defpath},
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("subscription CLI timeout") from None
        payload = {}
        completed = {}
        failed = False
        if system == "opus":
            try:
                payload = json.loads(result.stdout)
            except json.JSONDecodeError:
                pass
        else:
            for line in result.stdout.splitlines():
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if event.get("type") == "turn.completed":
                    completed = event
                if event.get("type") == "turn.failed":
                    failed = True
        if result.returncode or payload.get("is_error") or failed:
            message = result.stderr + result.stdout
            reason = classify_error(message)
            if reason == "subscription rate limit":
                from .quota import maybe_defer

                if detail := maybe_defer(system, message):
                    raise RuntimeError(detail)
            raise RuntimeError(f"{system} CLI exited {result.returncode} ({reason})")
        receipt = {
            "model": MODELS[system][0],
            "mode": "subscription",
            "workspace": "bubblewrap",
            "cli": "claude" if system == "opus" else "codex",
        }
        if system == "opus":
            receipt.update(
                {
                    key: payload[key]
                    for key in (
                        "subtype",
                        "num_turns",
                        "duration_ms",
                        "usage",
                        "modelUsage",
                    )
                    if key in payload
                }
            )
        else:
            receipt["usage"] = completed.get("usage")
        try:
            return collect_configs(config_dir, expected), receipt
        except CandidateFilesError as exc:
            exc.receipt = receipt
            raise
