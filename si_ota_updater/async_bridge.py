"""Background asyncio event loop bridge for thread-safe tkinter integration."""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
from typing import Any, Coroutine, TypeVar

T = TypeVar("T")


class AsyncLoopThread:
    """Runs an independent asyncio event loop on a background daemon thread."""

    def __init__(self, name: str = "BleAsyncLoop") -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name=name, daemon=True)
        self._started = threading.Event()
        self._stopped = False

    def start(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()
            self._started.wait(timeout=5.0)

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._started.set()
        self._loop.run_forever()

    def submit(self, coro: Coroutine[Any, Any, T]) -> concurrent.futures.Future[T]:
        """Schedule a coroutine on the background event loop from any thread."""
        if self._stopped:
            raise RuntimeError("AsyncLoopThread 已经停止")
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    def call_soon_threadsafe(self, callback: Any, *args: Any) -> None:
        if not self._stopped:
            self._loop.call_soon_threadsafe(callback, *args)

    def create_event(self) -> asyncio.Event:
        """Create an asyncio.Event bound to the background loop."""
        future = self.submit(self._make_event())
        return future.result(timeout=5.0)

    @staticmethod
    async def _make_event() -> asyncio.Event:
        return asyncio.Event()

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread.is_alive():
            self._thread.join(timeout=3.0)
