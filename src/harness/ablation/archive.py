"""Portable Note–Tag result snapshots, replayed only by the Docker executor."""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import logging
import stat
import sys
import tempfile
import zipfile
from pathlib import Path

from src.codebase_archive import MAX_BYTES, MAX_ENTRIES, MAX_GZIP
from src.config import has_model_credential, settings
from src.harness.ablation.fixture import copy_fixture
from src.harness.ablation.measure import count_test_functions, measure_codebase, measure_tag_api, task_satisfied
from src.harness.publish_guard import is_sensitive_path
from src.harness.workspace import _git

logger = logging.getLogger(__name__)


def save_snapshot(repo: Path, output: Path) -> str:
    """Archive committed files only, without Git metadata or local test artifacts."""
    _git(repo, "archive", "--format=zip", "--prefix=toy-repo/", "-o", str(output.resolve()), "HEAD")
    return hashlib.sha256(output.read_bytes()).hexdigest()


def unpack_snapshot(data: bytes, root: Path) -> Path:
    """Expand a bounded git archive under a new directory, accepting only regular files."""
    if not data or len(data) > MAX_GZIP:
        raise ValueError("Invalid archive size")
    dest = root / "toy-repo"
    dest.mkdir()
    total = 0
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if len(archive.infolist()) > MAX_ENTRIES:
            raise ValueError("Too many entries")
        for item in archive.infolist():
            parts = item.filename.removesuffix("/").split("/")
            if (
                parts[0] != "toy-repo" or item.filename != item.orig_filename
                or any(name.lower() in ("", ".", "..", ".git") or "\\" in name or ":" in name
                       or is_sensitive_path(name) for name in parts)
                or item.flag_bits & 1
                or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG, stat.S_IFDIR)
            ):
                raise ValueError("Invalid result archive entry")
            if item.is_dir():
                continue
            total += item.file_size
            if total > MAX_BYTES:
                raise ValueError("Expanded archive is too large")
            output = dest.joinpath(*parts[1:])
            output.parent.mkdir(parents=True, exist_ok=True)
            with output.open("xb") as handle:
                handle.write(archive.read(item))
    if not (dest / "src/main.py").is_file() or not (dest / "tests").is_dir():
        raise ValueError("Expected a Note–Tag result archive")
    return dest


def verify_snapshot(data: bytes) -> dict:
    """Use the same checks and baseline as the original pre-Tag experiment."""
    if settings.SANDBOX_MODE.strip().lower() != "docker" or has_model_credential():
        raise RuntimeError("Replay requires an isolated, keyless Docker project")
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        candidate = unpack_snapshot(data, root)
        original = copy_fixture(Path(settings.TOY_REPO_PATH), root / "baseline", pre_tag=True)
        measure = measure_codebase(str(candidate))
        measure["tests_added"] = measure["test_functions"] - count_test_functions(original)
        measure["tag_api"] = measure_tag_api(str(candidate))
        measure["measured"] = True
        return {
            "sha256": hashlib.sha256(data).hexdigest(), "accepted": task_satisfied(measure),
            "suite": measure["suite"], "tests_added": measure["tests_added"], "tag_api": measure["tag_api"],
            "mappers_ok": measure["mappers_ok"], "conventions_ok": measure["conventions_ok"],
            "lint_clean": measure["lint_clean"], "many_to_many": measure["many_to_many"],
        }


def main() -> int:
    try:
        data = base64.b64decode(sys.stdin.buffer.read(4 * ((MAX_GZIP + 2) // 3) + 1), validate=True)
        result = verify_snapshot(data)
    except (OSError, RuntimeError, ValueError, binascii.Error, zipfile.BadZipFile) as exc:
        logger.error("Archive verification failed (%s)", type(exc).__name__)
        return 2
    # Only the machine-readable result belongs on the launcher's stdout.
    sys.stdout.write("ARCHIVE_CHECK " + json.dumps(result, ensure_ascii=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
