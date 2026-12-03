"""Cancellation-safe ownership of bounded synchronous adapter operations."""

import asyncio
from collections.abc import Callable, Iterable
from typing import ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")


async def run_blocking(call: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """Run bounded I/O in a thread; drain it before propagating cancellation.

    The callable must enforce its own I/O timeouts and release resources in
    context managers. Python cannot kill a thread. Shielding preserves ownership
    until its transaction/pool checkout ends, including on repeated cancellation.
    Ordinary callable errors propagate unchanged to the owning adapter boundary.
    """
    task = asyncio.create_task(asyncio.to_thread(call, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break  # Discard provider details while preserving caller cancellation.
        if not task.cancelled():
            task.exception()  # Retrieve any failure without logging sensitive details.
        raise


async def cancel_and_drain(tasks: Iterable[asyncio.Task[T]]) -> None:
    """Cancel unfinished children once and await cleanup, even if cancelled again."""
    children = tuple(tasks)
    for task in children:
        if not task.done():
            task.cancel()
    cleanup = asyncio.gather(*children, return_exceptions=True)
    cancelled = False
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            cancelled = True
    cleanup.result()
    if cancelled:
        raise asyncio.CancelledError()
