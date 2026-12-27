"""Check task cancellation while a sensor is in flight, including socket teardown."""
from __future__ import annotations

import asyncio
import socket
import threading
from types import SimpleNamespace

import pytest

from src.agents.evaluator import EvaluatorAgent
from src.config import settings
from src.harness.sandbox import client
from src.harness.sandbox.commands import interrupt_with, run_sensor
from src.harness.sandbox.protocol import read_frame
from src.tools.registry import registry


async def test_cancelled_evaluator_stops_host_pytest_before_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SANDBOX_MODE", "host")
    (tmp_path / "test_long.py").write_text(
        "import time\nfrom pathlib import Path\n"
        "def test_long():\n"
        "    Path('started').touch()\n"
        "    time.sleep(20)\n"
        "    Path('finished').touch()\n"
    )
    monkeypatch.setattr("src.agents.evaluator.run_lint", lambda *a, **kw: pytest.fail("late lint"))
    task = asyncio.create_task(EvaluatorAgent(None)._run_sensors(str(tmp_path)))
    try:
        async with asyncio.timeout(15):
            while not (tmp_path / "started").exists():
                assert not task.done()
                await asyncio.sleep(0.025)
        assert not task.done()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
    assert not (tmp_path / "finished").exists()


async def test_cancelling_executor_command_disconnects_the_active_socket(monkeypatch):
    local, remote = socket.socketpair()
    with local, remote:
        remote.settimeout(5)
        wrapped = SimpleNamespace(
            settimeout=local.settimeout, connect=lambda _: None, sendall=local.sendall,
            recv=local.recv, close=local.close, shutdown=local.shutdown,
        )
        monkeypatch.setattr(client, "socket", SimpleNamespace(
            socket=lambda *args: wrapped, AF_UNIX=0, SOCK_STREAM=0, SHUT_RDWR=socket.SHUT_RDWR,
        ))
        waiting = asyncio.create_task(run_sensor(client.ping, 10))
        assert b"ping" in await asyncio.to_thread(read_frame, remote, 1024)
        waiting.cancel()
        # Mimic the executor: EOF stops the command and closes its side.
        # On Windows the client's select() can wait for the peer's FIN.
        assert await asyncio.to_thread(remote.recv, 1) == b""
        remote.close()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(waiting, 3)


async def test_generator_sensor_cancellation_is_independent_of_other_commands(monkeypatch):
    ready = [threading.Event(), threading.Event()]
    stopped = [threading.Event(), threading.Event()]

    def sensor(path, **kwargs):
        idx = int(path)
        with interrupt_with(stopped[idx].set):
            ready[idx].set()
            if not stopped[idx].wait(5):
                raise TimeoutError
        return idx

    monkeypatch.setattr(registry.get_tool("run_tests"), "func", sensor)
    tasks = [asyncio.create_task(registry.execute("run_tests", path=str(i))) for i in range(2)]
    try:
        async with asyncio.timeout(3):
            while not all(flag.is_set() for flag in ready):
                await asyncio.sleep(0.01)
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        assert stopped[0].is_set() and not stopped[1].is_set()
    finally:
        for signal in stopped:
            signal.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert tasks[1].result() == 1
