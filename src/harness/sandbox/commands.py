"""Run blocking sensors without blocking the API or orphaning a cancelled command."""
from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from typing import TypeVar

T = TypeVar("T")


class _Command:
    """One request, shared by the event loop and its worker thread."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cancelled = False
        self.stop: Callable[[], None] | None = None

    def cancel(self) -> None:
        with self.lock:
            self.cancelled = True
            if self.stop is not None:
                with suppress(OSError):
                    self.stop()


_command: ContextVar[_Command | None] = ContextVar("sensor_command", default=None)


@contextmanager
def interrupt_with(stop: Callable[[], None]) -> Iterator[None]:
    """Bind cancellation to exactly the subprocess or socket currently in use."""
    command = _command.get()
    if command is None:
        yield
        return
    with command.lock:
        if command.cancelled:
            with suppress(OSError):
                stop()
            raise asyncio.CancelledError
        command.stop = stop
    try:
        yield
    finally:
        with command.lock:
            command.stop = None


async def run_sensor(func: Callable[..., T], *args, **kwargs) -> T:
    """Wait for the command to stop before allowing workspace cleanup."""
    command = _Command()
    token = _command.set(command)
    try:
        worker = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            command.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            raise
    finally:
        _command.reset(token)
