"""Use a bounded Gemini model for DeepEval's synthetic answer quality checks."""

from asyncio import to_thread

from deepeval.models import DeepEvalBaseLLM
from pydantic import BaseModel

from hr_intelligence_platform.backend.adapters.models import StructuredChat
from hr_intelligence_platform.backend.domain import Contract, Text
from hr_intelligence_platform.backend.domain.errors import ProviderUnavailable


class _JudgeText(Contract):
    answer: Text


class GoogleJudge(DeepEvalBaseLLM):
    """Adapt an existing Gemini transport for DeepEval without implicit provider selection."""

    def __init__(self, chat: StructuredChat, name: str) -> None:
        self._chat = chat
        self._remaining = 2
        super().__init__(model=name)

    def load_model(self) -> StructuredChat:
        """Return the injected model rather than loading another client."""
        return self._chat

    def get_model_name(self) -> str:
        """Report the configured Gemini model ID."""
        return self.name

    def generate(self, prompt: str, schema: type[BaseModel] | None = None) -> str | BaseModel:
        """Score with one provider attempt per call and at most two calls per case."""
        if self._remaining <= 0:
            raise ProviderUnavailable("Judge call budget exceeded")
        self._remaining -= 1
        result = self._chat.generate("Follow the synthetic evaluation rubric.", prompt, schema or _JudgeText)
        return result.answer if isinstance(result, _JudgeText) else result

    async def a_generate(self, prompt: str, schema: type[BaseModel] | None = None) -> str | BaseModel:
        """Delegate asynchronous scoring to the same bounded implementation."""
        return await to_thread(self.generate, prompt, schema)
