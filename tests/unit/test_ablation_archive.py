"""A saved result remains verifiable without a checkout, account or model."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import stat
import zipfile
from pathlib import Path

import pytest

from scripts import run_live_smoke as launcher
from src.config import settings
from src.harness.ablation import archive
from src.harness.ablation.fixture import copy_fixture


def _zip(name: str, *, symlink: bool = False) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("toy-repo/src/main.py", "value = 1")
        z.writestr("toy-repo/tests/test_main.py", "def test_example(): pass")
        info = zipfile.ZipInfo(name)
        # ZipInfo normalizes backslashes on Windows. Keep the exact member
        # name on the wire so both platforms exercise the same input.
        info.filename = name
        if symlink:
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
        z.writestr(info, "example")
    return data.getvalue()


def test_git_snapshot_contains_only_committed_project_files(tmp_path):
    fixture = copy_fixture(Path(__file__).resolve().parents[2] / "toy-repo", tmp_path / "source")
    (fixture / "untracked.py").write_text("unused = True")
    (fixture / ".env").write_text("TEST=private")
    target = tmp_path / "candidate.zip"
    digest = archive.save_snapshot(fixture, target)
    assert digest == hashlib.sha256(target.read_bytes()).hexdigest()
    root = archive.unpack_snapshot(target.read_bytes(), tmp_path)
    assert (root / "src/main.py").read_bytes() == (fixture / "src/main.py").read_bytes()
    assert not any((root / name).exists() for name in (".git", "untracked.py", ".env"))
    with pytest.raises(FileExistsError):
        archive.unpack_snapshot(target.read_bytes(), tmp_path)


@pytest.mark.parametrize("name", [
    "toy-repo/../outside", "src/other.py", "toy-repo/./name", "toy-repo/dir\\name.py",
    "toy-repo/.git/config", "toy-repo/.env", "toy-repo/.ssh/id", "/absolute", "toy-repo/C:/path",
])
def test_disallowed_archive_members_are_rejected(tmp_path, name):
    with pytest.raises(ValueError, match="entry"):
        archive.unpack_snapshot(_zip(name), tmp_path)
    assert not (tmp_path / "outside").exists()


def test_links_and_expansion_limits_are_enforced(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="entry"):
        archive.unpack_snapshot(_zip("toy-repo/link", symlink=True), tmp_path)
    target = tmp_path / "other"
    target.mkdir()
    monkeypatch.setattr(archive, "MAX_BYTES", 15)
    with pytest.raises(ValueError, match="large"):
        archive.unpack_snapshot(_zip("toy-repo/extra"), target)


@pytest.mark.parametrize(("mode", "key"), [("host", ""), ("docker", "configured")])
def test_replay_never_executes_with_credentials_or_in_host_mode(monkeypatch, mode, key):
    monkeypatch.setattr(settings, "SANDBOX_MODE", mode)
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", key)
    with pytest.raises(RuntimeError, match="keyless"):
        archive.verify_snapshot(b"unused")


def test_launcher_checks_all_archives_without_forwarding_the_key(tmp_path, monkeypatch):
    key = "configured-but-not-needed"
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", key)
    paths = [tmp_path / f"trial-{n}.zip" for n in range(2)]
    for n, path in enumerate(paths):
        path.write_bytes(_zip(f"toy-repo/file-{n}"))
    received = []

    def capture(*args, stdin="", **kwargs):
        assert key not in str(args) and key not in stdin and "pip" not in args
        if not stdin:
            return ""
        assert args[-1] == "src.harness.ablation.archive"
        data = base64.b64decode(stdin, validate=True)
        received.append(data)
        result = {"accepted": len(received) > 1, "sha256": hashlib.sha256(data).hexdigest()}
        return "ARCHIVE_CHECK " + json.dumps(result)

    monkeypatch.setattr(launcher, "_docker", capture)
    assert launcher.run(check_only=False, archives=paths) == 1
    assert received == [p.read_bytes() for p in paths]
    assert launcher.run(check_only=False, archives=[]) == 2


def test_launcher_rejects_an_unrelated_snapshot_digest(tmp_path, monkeypatch):
    path = tmp_path / "trial.zip"
    path.write_bytes(_zip("toy-repo/name"))
    monkeypatch.setattr(launcher, "_docker", lambda *a, **k: 'ARCHIVE_CHECK {"sha256":"other","accepted":true}')
    with pytest.raises(RuntimeError, match="changed"):
        launcher._replay("container", [path])


def test_verification_protocol_keeps_errors_out_of_the_result(monkeypatch, capsys, caplog):
    def source(data):
        return io.TextIOWrapper(io.BytesIO(data), encoding="utf-8")

    monkeypatch.setattr(archive.sys, "stdin", source(base64.b64encode(b"snapshot")))
    monkeypatch.setattr(archive, "verify_snapshot", lambda data: {"accepted": data == b"snapshot"})
    assert archive.main() == 0
    assert capsys.readouterr().out == 'ARCHIVE_CHECK {"accepted": true}\n'
    monkeypatch.setattr(archive.sys, "stdin", source(b"invalid!"))
    assert archive.main() == 2
    assert not capsys.readouterr().out and "verification failed" in caplog.text
