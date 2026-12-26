"""Remote log multiplicity and daemon initialization."""

import io
import tarfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from nika.remote.artifacts import LogProgress, append_missing_lines, unpack_session_dir
from nika.remote.config import daemon_token

pytestmark = pytest.mark.unit


def test_full_merge_preserves_multiplicity(tmp_path):
    log = tmp_path / "nika.jsonl"
    log.write_text('{"local":1}\n{}\n')
    for _ in range(2):
        append_missing_lines(log, "{}\n{}\n{}\n")
    assert log.read_text() == '{"local":1}\n{}\n{}\n{}\n'


def test_live_chunks_overlap_with_full_pulls(tmp_path):
    log = tmp_path / "messages.jsonl"
    progress = LogProgress()
    line = '{"text":"repeated"}\n'
    append_missing_lines(log, line, progress)
    append_missing_lines(log, line, progress)
    append_missing_lines(log, line * 3)
    append_missing_lines(log, line * 2, progress)
    assert log.read_text() == line * 4


def test_poll_full_pull_and_truncation(tmp_path, monkeypatch):
    from nika.remote import workflows
    from nika.remote.protocol import SessionLogResponse

    monkeypatch.setattr(
        workflows, "SessionStore", lambda: SimpleNamespace(mutation_lock=nullcontext)
    )
    line = '{"same":1}\n'
    log = tmp_path / "nika.jsonl"
    remote = line

    class Reader:
        def read_log(self, session_id, name, offset):
            data = remote if name == log.name else ""
            return SessionLogResponse(
                data=data[offset:] if offset <= len(data) else data,
                offset=len(data),
                server_time=0,
            )

    follower = workflows.RemoteLogFollower(Reader(), "s", tmp_path)
    follower.poll()
    remote += line
    follower.poll()
    assert log.read_text() == remote
    remote += line
    append_missing_lines(log, remote)
    follower.poll()
    assert log.read_text() == remote
    remote = "{}\n"
    follower.poll()
    remote += "{}\n"
    follower.poll()
    append_missing_lines(log, remote)
    assert log.read_text() == line * 3 + remote


def test_daemon_token_concurrent_first_use(tmp_path, monkeypatch):
    monkeypatch.delenv("NIKA_REMOTE_TOKEN", raising=False)
    monkeypatch.setenv("NIKA_STATE_DIR", str(tmp_path))
    with ThreadPoolExecutor(max_workers=8) as pool:
        tokens = list(pool.map(lambda _: daemon_token(), range(24)))
    path = tmp_path / "remote_token"
    assert tokens[0] and set(tokens) == {path.read_text().strip()}
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("name", ["../escape.txt", "../outside.jsonl", "link/x.jsonl"])
def test_unpack_never_writes_outside_the_session(tmp_path, name):
    outside = tmp_path / "outside.jsonl"
    outside.write_text("{}\n")
    dest = tmp_path / "session"
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w:gz") as tar:
        if name.startswith("link/"):
            link = tarfile.TarInfo("link")
            link.type, link.linkname = tarfile.SYMTYPE, ".."
            tar.addfile(link)
        member = tarfile.TarInfo(name)
        member.size = 4
        tar.addfile(member, io.BytesIO(b"{1}\n"))
    with pytest.raises(tarfile.FilterError):
        unpack_session_dir(payload.getvalue(), dest)
    assert outside.read_text() == "{}\n"
    assert (
        not (tmp_path / "escape.txt").exists() and not (tmp_path / "x.jsonl").exists()
    )
