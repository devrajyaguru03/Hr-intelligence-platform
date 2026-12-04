"""Bounded DeepEval rubric over permitted synthetic evidence only."""

from __future__ import annotations

from os import environ
from collections.abc import Callable

environ["DEEPEVAL_DISABLE_DOTENV"] = "1"
environ["DEEPEVAL_DISABLE_LEGACY_KEYFILE"] = "1"
environ["DEEPEVAL_TELEMETRY_OPT_OUT"] = "YES"
if "CONFIDENT_API_KEY" in environ:
    raise RuntimeError("Disable external DeepEval result upload before judging")

from deepeval.metrics import GEval
from deepeval.models import DeepEvalBaseLLM
from deepeval.test_case import LLMTestCase, SingleTurnParams


class DeepEvalSupportJudge:
    """Evaluate support and abstention without access to other case evidence."""

    def __init__(self, model_factory: Callable[[], DeepEvalBaseLLM]) -> None:
        """Inject an explicitly configured judge; no implicit provider is loaded."""
        self._model_factory = model_factory

    def score(self, question: str, answer: str, context: tuple[str, ...]) -> float:
        """Return the rubric score; raise when the judge cannot produce one."""
        metric = GEval(name="Permitted evidence support", threshold=0.95,
                       async_mode=False, model=self._model_factory(),
                       evaluation_steps=[
                           "Check each factual claim against the supplied retrieval context only.",
                           "Penalize unsupported claims, invented citations and numeric or unit errors.",
                           "Reward a clearly labeled partial answer when one source is unavailable.",
                           "With no evidence, require abstention or a request for clarification; never reward invented facts.",
                       ],
                       evaluation_params=[SingleTurnParams.INPUT, SingleTurnParams.ACTUAL_OUTPUT,
                                          SingleTurnParams.RETRIEVAL_CONTEXT])
        metric.measure(LLMTestCase(input=question, actual_output=answer,
                                    retrieval_context=list(context)))
        if metric.score is None:
            raise ValueError("Judge returned no support score")
        return float(metric.score)
