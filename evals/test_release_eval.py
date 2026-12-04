"""Offline DeepEval rubric protocol check; live quality is an explicitly opted-in CLI run."""

from os import environ

environ["DEEPEVAL_DISABLE_DOTENV"] = "1"
environ["DEEPEVAL_DISABLE_LEGACY_KEYFILE"] = "1"
environ["DEEPEVAL_TELEMETRY_OPT_OUT"] = "YES"

from deepeval.models import DeepEvalBaseLLM
from pydantic import BaseModel

from evals.evaluators.support import DeepEvalSupportJudge


class ScriptedJudge(DeepEvalBaseLLM):
    """Return schema-conforming synthetic scores without any external service."""

    def load_model(self) -> None:
        """Require no model connection for a protocol check."""
        return None

    def get_model_name(self) -> str:
        """Label this as a scripted check rather than real quality measurement."""
        return "scripted-offline"

    def generate(self, prompt: str, schema: type[BaseModel] | None = None) -> BaseModel:
        """Return a fixed schema result; never retain the judge prompt."""
        if schema is None:
            raise ValueError("A typed judge response is required")
        return schema(score=10, reason="Synthetic supported answer")

    async def a_generate(self, prompt: str, schema: type[BaseModel] | None = None) -> BaseModel:
        """Use the same local schema response for asynchronous invocation."""
        return self.generate(prompt, schema)


def test_release_support_rubric_uses_injected_judge() -> None:
    """Exercise the installed DeepEval API without a paid judge call."""
    judge = DeepEvalSupportJudge(lambda: ScriptedJudge(model="scripted-offline"))
    assert judge.score("How many leave days?", "18 days.", ("18 days.",)) == 1.0
