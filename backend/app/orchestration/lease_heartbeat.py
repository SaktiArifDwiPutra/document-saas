"""Shared cooperative lease-heartbeat runner for Backend in-process execution paths."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class LeaseAbortSignal:
    """Thread-safe abort flag raised when a running job loses its PostgreSQL lease."""

    thread_event: threading.Event = field(default_factory=threading.Event)
    aborted: bool = False

    def trigger(self) -> None:
        self.aborted = True
        self.thread_event.set()

    def check_not_aborted(self) -> None:
        if self.aborted or self.thread_event.is_set():
            raise RuntimeError("lease_lost")


async def run_with_attempt_heartbeat[TResult](
    *,
    interval_seconds: float,
    renew_fn: Callable[[], Awaitable[bool]],
    work_fn: Callable[[], Coroutine[Any, Any, TResult]],
    abort_signal: LeaseAbortSignal | None = None,
) -> tuple[TResult | None, bool]:
    """Run work_fn concurrently with periodic renew_fn calls; cancel/discard on lease loss.

    Returns ``(result, lease_lost)``.
    """
    signal = abort_signal or LeaseAbortSignal()
    stop_event = asyncio.Event()
    work_task: asyncio.Task[TResult] = asyncio.create_task(work_fn())

    async def _heartbeat_loop() -> None:
        while not stop_event.is_set() and not signal.aborted:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
                return
            except TimeoutError:
                pass
            if stop_event.is_set() or signal.aborted:
                return
            try:
                still_valid = await renew_fn()
            except Exception as exc:
                logger.warning(
                    "In-process heartbeat renewal error exc_type=%s",
                    type(exc).__name__,
                )
                continue
            if not still_valid:
                signal.trigger()
                if not work_task.done():
                    work_task.cancel()
                return

    hb_task = asyncio.create_task(_heartbeat_loop())
    try:
        try:
            result = await work_task
        except (asyncio.CancelledError, RuntimeError):
            if signal.aborted:
                return None, True
            raise
        if signal.aborted:
            return None, True
        return result, False
    finally:
        stop_event.set()
        if not hb_task.done():
            hb_task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await hb_task
