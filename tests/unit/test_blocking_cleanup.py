"""Cancellation cannot detach synchronous adapter work from its resource owner."""

import asyncio
from threading import Event

import pytest

from hr_intelligence_platform.backend.application.blocking import run_blocking


@pytest.mark.parametrize("fails", [False, True])
def test_repeated_cancellation_waits_for_blocking_resource_cleanup(fails):
    async def execute():
        loop = asyncio.get_running_loop()
        started, release, closed = asyncio.Event(), Event(), Event()
        def operation():
            loop.call_soon_threadsafe(started.set)
            try:
                assert release.wait(2), "Test must release the bounded operation"
                if fails:
                    raise RuntimeError("synthetic-secret")
                return 6
            finally:
                closed.set()
        task = asyncio.create_task(run_blocking(operation))
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and not closed.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()
    asyncio.run(execute())


def test_blocking_result_and_ordinary_failure_contract():
    async def execute():
        assert await run_blocking(lambda: 6) == 6
        def failed():
            raise ValueError("Synthetic failure")
        with pytest.raises(ValueError, match="Synthetic failure"):
            await run_blocking(failed)
    asyncio.run(execute())
