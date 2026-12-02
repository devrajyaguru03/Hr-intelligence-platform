"""The asynchronous agent model closes every provider client on success and failure."""

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hr_intelligence_platform.backend.adapters.model_config import ModelConfig
from hr_intelligence_platform.backend.adapters.model_resources import open_document_model


@pytest.mark.parametrize("fails", [False, True])
def test_agent_model_lifecycle_closes_async_and_sync_clients(monkeypatch, fails):
    closed = []
    async_close = AsyncMock()
    model = SimpleNamespace(client=SimpleNamespace(aio=SimpleNamespace(aclose=async_close)))

    @contextmanager
    def transport(*args):
        try:
            yield SimpleNamespace(model=model)
        finally:
            closed.append(True)

    monkeypatch.setattr("hr_intelligence_platform.backend.adapters.model_resources.open_google_chat", transport)

    async def invoke():
        async with open_document_model(ModelConfig(), {}) as actual:
            assert actual is model
            if fails:
                raise ValueError("synthetic failure")

    if fails:
        with pytest.raises(ValueError, match="synthetic"):
            asyncio.run(invoke())
    else:
        asyncio.run(invoke())
    async_close.assert_awaited_once()
    assert closed == [True]
