"""HTTP client for the local AgentForge stack.

``agentforge`` does not call ``run_task`` in this process. It uploads the one
repository the operator named, then creates and polls a task.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from src.codebase_archive import CodebaseRejectedError, pack_repository
from src.result_branch import (
    BundleRejectedError,
    ResultBranchConflictError,
    ResultBranchPushRejectedError,
    install_bundle,
    push_branch,
)

LOCAL_API_KEY = "agentforge-local-dev-key"
_SK = re.compile(r"sk-[A-Za-z0-9_\-]{6,}")


class CliError(Exception):
    def __init__(self, summary: dict) -> None:
        super().__init__(summary.get("error") or summary.get("error_code"))
        self.summary = summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentforge")
    parser.add_argument("request", nargs="?", default="", help="What the agent should change")
    parser.add_argument("--codebase", default="", help="Host git repository that already has HEAD")
    parser.add_argument(
        "--import-task",
        default="",
        help="Write one stored result branch into --codebase. Does not check it out.",
    )
    parser.add_argument("--api-url", default=os.environ.get("AGENTFORGE_API_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--api-key", default=None, help="X-API-Key. Defaults to API_KEY, then the local compose key")
    parser.add_argument("--executor", choices=("deterministic", "pge"), default="deterministic")
    parser.add_argument("--change-path", default="", help="Relative .py path for the deterministic demo")
    parser.add_argument("--change-file", default="", help="File whose contents are written by the demo")
    parser.add_argument("--change-content", default="", help="Demo file contents, instead of --change-file")
    parser.add_argument("--push", action="store_true", help="Fast-forward only this result branch. Off by default.")
    parser.add_argument("--remote", default="origin", help="Remote name or file URL. Used only with --push.")
    parser.add_argument("--list-tasks", action="store_true", help="List tasks on the API newest first and exit.")
    parser.add_argument("--status", default="", choices=(
        "pending", "running", "completed", "failed", "interrupted", "cancelled",
    ), help="Status filter for --list-tasks.")
    parser.add_argument("--limit", type=int, default=50, help="Page size for --list-tasks (1-200).")
    parser.add_argument("--offset", type=int, default=0, help="Page offset for --list-tasks.")
    parser.add_argument("--cancel-task", default="", help="Cancel this task id and exit.")
    parser.add_argument("--delete-task", default="", help="Delete one terminal task id and exit.")
    parser.add_argument(
        "--retry-task", default="",
        help="Retry a failed/interrupted/cancelled task as a new task and wait for it.",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    try:
        summary = execute(argv)
    except CliError as exc:
        summary = exc.summary
    failed = summary.get("status") not in ("completed", "listed", "deleted")
    sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    raise SystemExit(1 if failed else 0)


def execute(argv: list[str] | None = None) -> dict:
    args = build_parser().parse_args(argv)
    key = _api_key(args.api_key)
    base = _api_url(args.api_url)
    if args.list_tasks:
        return _list_tasks(args, key, base)
    if args.cancel_task.strip():
        return _cancel_task(args, key, base)
    if args.delete_task.strip():
        return _delete_task(args, key, base)
    if args.retry_task.strip():
        return _retry_task(args, key, base)
    if args.import_task.strip():
        return _import_existing(args, key, base)
    if not args.request.strip():
        raise _failed("codebase_rejected", "pass the request to run, or pass --import-task")
    if not args.codebase.strip():
        raise _failed("codebase_rejected", "pass --codebase pointing at one existing git repository")
    change = _change(args)
    try:
        blob = pack_repository(Path(args.codebase))
    except CodebaseRejectedError as exc:
        raise _failed("codebase_rejected", str(exc)) from None
    uploaded = _request(
        "POST",
        f"{base}/api/v1/codebases",
        key,
        blob,
        "application/gzip",
    )
    codebase_path = str(uploaded.get("codebase_path") or "")
    if not codebase_path:
        raise _failed("codebase_rejected", "the API did not return a codebase path")
    options: dict = {"executor": args.executor}
    if change is not None:
        options["change"] = change
    created = _request(
        "POST",
        f"{base}/api/v1/tasks/",
        key,
        json.dumps(
            {"intent": args.request, "codebase": {"type": "local_path", "path": codebase_path}, "options": options}
        ).encode(),
        "application/json",
    )
    task_id = str(created.get("task_id") or "")
    if not task_id:
        raise _failed("task_failed", "the API did not return a task id")
    body = _await_terminal(base, key, task_id)
    summary = _summary(body)
    # Only a completed run is written into the developer repository.
    # Failed, interrupted and cancelled branches stay on the API until --import-task.
    if summary.get("status") == "completed" and summary.get("result_branch"):
        _import_branch(Path(args.codebase), base, key, task_id, summary, args.push, args.remote)
    return summary


_TERMINAL_STATUSES = {"completed", "failed", "interrupted", "cancelled"}


def _await_terminal(base: str, key: str, task_id: str) -> dict:
    for _ in range(180):
        body = _request("GET", f"{base}/api/v1/tasks/{task_id}", key, None, None)
        if body.get("status") in _TERMINAL_STATUSES:
            return body
        _sleep()
    raise _failed("api_timeout", "the task did not finish", task_id=task_id)


def _list_tasks(args: argparse.Namespace, key: str, base: str) -> dict:
    query = urllib.parse.urlencode(
        {"limit": args.limit, "offset": args.offset, **({"status": args.status} if args.status else {})}
    )
    body = _request("GET", f"{base}/api/v1/tasks/?{query}", key, None, None)
    tasks = []
    for item in body.get("tasks") or []:
        if not isinstance(item, dict):
            continue
        tasks.append(
            {
                "task_id": item.get("task_id"),
                "status": item.get("status"),
                "intent": _redact(str(item.get("intent") or "")),
                "error_code": item.get("error_code"),
                "result_branch": item.get("result_branch"),
                "created_at": item.get("created_at"),
            }
        )
    return {"status": "listed", "tasks": tasks, "total": body.get("total", len(tasks))}


def _cancel_task(args: argparse.Namespace, key: str, base: str) -> dict:
    task_id = args.cancel_task.strip()
    body = _request("POST", f"{base}/api/v1/tasks/{task_id}/cancel", key, b"", "application/json")
    return _summary(body)


def _delete_task(args: argparse.Namespace, key: str, base: str) -> dict:
    task_id = args.delete_task.strip()
    _request("DELETE", f"{base}/api/v1/tasks/{task_id}", key, None, None)
    return {
        "task_id": task_id,
        "status": "deleted",
        "final_verdict": None,
        "error_code": None,
        "error": None,
        "degradations": [],
        "result_branch": None,
        "code_diff": "",
        "demo_completed": False,
        "acceptance": None,
    }


def _retry_task(args: argparse.Namespace, key: str, base: str) -> dict:
    task_id = args.retry_task.strip()
    created = _request("POST", f"{base}/api/v1/tasks/{task_id}/retry", key, b"", "application/json")
    new_task_id = str(created.get("task_id") or "")
    if not new_task_id:
        raise _failed("task_failed", "the API did not return a task id", task_id=task_id)
    body = _await_terminal(base, key, new_task_id)
    summary = _summary(body)
    if summary.get("status") == "completed" and summary.get("result_branch") and args.codebase.strip():
        _import_branch(Path(args.codebase), base, key, new_task_id, summary, args.push, args.remote)
    return summary


def _import_existing(args: argparse.Namespace, key: str, base: str) -> dict:
    if not args.codebase.strip():
        raise _failed("codebase_rejected", "pass --codebase pointing at one existing git repository")
    task_id = args.import_task.strip()
    body = _request("GET", f"{base}/api/v1/tasks/{task_id}", key, None, None)
    summary = _summary(body)
    status = summary.get("status")
    if status not in _TERMINAL_STATUSES or not summary.get("result_branch"):
        raise _failed("result_branch_missing", "the task has no result branch to import", task_id=task_id)
    _import_branch(Path(args.codebase), base, key, task_id, summary, args.push, args.remote)
    return summary


def _import_branch(
    repo: Path,
    base: str,
    key: str,
    task_id: str,
    summary: dict,
    push: bool,
    remote: str,
) -> None:
    try:
        payload = _request_bytes("GET", f"{base}/api/v1/tasks/{task_id}/bundle", key)
        install_bundle(repo, str(summary["result_branch"]), payload)
    except ResultBranchConflictError as exc:
        summary["status"] = "failed"
        summary["error_code"] = "result_branch_conflict"
        summary["error"] = _redact(str(exc))
        return
    except BundleRejectedError as exc:
        summary["status"] = "failed"
        summary["error_code"] = "result_branch_missing"
        summary["error"] = _redact(str(exc))
        return
    if not push or summary.get("status") != "completed":
        return
    try:
        push_branch(repo, str(summary["result_branch"]), remote)
    except ResultBranchPushRejectedError as exc:
        summary["status"] = "failed"
        summary["error_code"] = "result_branch_push_rejected"
        summary["error"] = _redact(str(exc))
    except BundleRejectedError as exc:
        summary["status"] = "failed"
        summary["error_code"] = "result_branch_push_failed"
        summary["error"] = _redact(str(exc))


def _api_key(explicit: str | None) -> str:
    if explicit is not None:
        key = explicit.strip()
    elif "API_KEY" in os.environ:
        key = os.environ["API_KEY"].strip()
    else:
        key = LOCAL_API_KEY
    if not key:
        raise _failed("unauthorized", "Invalid or missing API key")
    return key


def _api_url(value: str) -> str:
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"} or parsed.username:
        raise _failed("api_unreachable", "API URL must be http://127.0.0.1 or http://localhost")
    return value.rstrip("/")


def _change(args: argparse.Namespace) -> dict | None:
    if args.executor != "deterministic":
        if args.change_path or args.change_file or args.change_content:
            raise _failed("codebase_rejected", "file changes are only sent for the deterministic demo")
        return None
    has_file = bool(args.change_file)
    has_text = bool(args.change_content)
    if not args.change_path or has_file == has_text:
        raise _failed(
            "codebase_rejected",
            "the deterministic demo needs --change-path and one of --change-file or --change-content",
        )
    if args.change_file:
        content = Path(args.change_file).read_text(encoding="utf-8")
    else:
        content = args.change_content
    if not content.strip():
        raise _failed("codebase_rejected", "change content must not be empty")
    return {"path": args.change_path, "content": content}


def _open(method: str, url: str, key: str, body: bytes | None, content_type: str | None) -> tuple[int, bytes]:
    headers = {"X-API-Key": key}
    if content_type is not None:
        headers["Content-Type"] = content_type
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except urllib.error.URLError as exc:
        raise _failed("api_unreachable", "the local API is not reachable") from exc


def _request(method: str, url: str, key: str, body: bytes | None, content_type: str | None) -> dict:
    status, raw = _open(method, url, key, body, content_type)
    if status == 401:
        raise _failed("unauthorized", "Invalid or missing API key")
    try:
        payload = json.loads(raw.decode()) if raw else {}
    except json.JSONDecodeError as exc:
        raise _failed("task_failed", "the API returned a response that was not JSON") from exc
    if status >= 400:
        detail = payload.get("detail") if isinstance(payload, dict) else None
        code = "codebase_rejected" if status < 500 else "task_failed"
        raise _failed(code, str(detail or "the API rejected the request"))
    if not isinstance(payload, dict):
        raise _failed("task_failed", "the API returned a response that was not JSON")
    return payload


def _request_bytes(method: str, url: str, key: str) -> bytes:
    status, raw = _open(method, url, key, None, None)
    if status == 401:
        raise _failed("unauthorized", "Invalid or missing API key")
    if status == 404:
        raise BundleRejectedError("result branch is not available")
    if status >= 400:
        raise BundleRejectedError("the API rejected the result branch")
    return raw


def _summary(body: dict) -> dict:
    result = body.get("result") if isinstance(body.get("result"), dict) else {}
    degradations = []
    for item in result.get("degradations") or []:
        if isinstance(item, dict):
            degradations.append({"code": item.get("code"), "message": _redact(str(item.get("message") or ""))})
    error = body.get("error")
    return {
        "task_id": body.get("task_id"),
        "status": body.get("status"),
        "final_verdict": result.get("final_verdict"),
        "error_code": body.get("error_code"),
        "error": _redact(str(error)) if error else None,
        "degradations": degradations,
        "result_branch": result.get("result_branch"),
        "code_diff": _redact(str(result.get("code_diff") or "")),
        "demo_completed": result.get("demo_completed"),
        "acceptance": result.get("acceptance"),
    }


def _failed(code: str, message: str, task_id: str | None = None) -> CliError:
    return CliError(
        {
            "task_id": task_id,
            "status": "failed",
            "final_verdict": None,
            "error_code": code,
            "error": _redact(message),
            "degradations": [],
            "result_branch": None,
            "code_diff": "",
            "demo_completed": False,
            "acceptance": None,
        }
    )


def _redact(text: str) -> str:
    return _SK.sub("[redacted]", text)


def _sleep() -> None:
    time.sleep(0.5)


if __name__ == "__main__":
    main()
