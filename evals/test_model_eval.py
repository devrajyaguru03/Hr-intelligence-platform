"""Run opt-in quality checks against the real chat adapter and a Gemini judge."""

from os import environ

import pytest

if environ.get("HR_RUN_MODEL_EVALS") != "1":
    pytest.skip("Live synthetic model evaluation requires opt-in", allow_module_level=True)

from deepeval import assert_test
from deepeval.dataset import EvaluationDataset
from deepeval.metrics import GEval
from deepeval.test_case import LLMTestCase, SingleTurnParams

from evals.evaluators.google_judge import GoogleJudge
from evals.run import CHAT_CANDIDATES, candidate_chat, case_evidence, load_dataset
from hr_intelligence_platform.backend.adapters.model_config import ModelConfig
from hr_intelligence_platform.backend.adapters.model_resources import open_google_chat
from hr_intelligence_platform.backend.adapters.models import StructuredChat

DATA = load_dataset()
CASES = tuple(case for case in DATA["cases"] if "expected" in case)


@pytest.mark.parametrize("candidate", CHAT_CANDIDATES)
@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_synthetic_answer_quality(candidate: str, case: dict) -> None:
    """Score support, completeness and abstention for a real adapter answer."""
    config = ModelConfig(max_attempts=1)
    passages, reports = case_evidence(case, DATA)
    with candidate_chat(candidate, environ) as model:
        actual = model.synthesize(case["question"], passages, reports)
    dataset = EvaluationDataset()
    dataset.add_test_case(LLMTestCase(
        input=case["question"], actual_output=actual, expected_output=case["expected"],
        retrieval_context=[passage.excerpt for passage in passages]
        + [report.model_dump_json() for report in reports],
    ))
    with open_google_chat(config, environ) as transport:
        metric = GEval(
            name="Synthetic evidence support", model=GoogleJudge(StructuredChat(transport, config), config.google_chat),
            evaluation_steps=[
                "Check that every factual claim is supported by the supplied evidence and expected answer.",
                "Check that the answer covers all requested facts that are available, preserving numbers and units.",
                "Require explicit abstention for unsupported or missing facts.",
            ],
            evaluation_params=[
                SingleTurnParams.ACTUAL_OUTPUT, SingleTurnParams.EXPECTED_OUTPUT,
                SingleTurnParams.RETRIEVAL_CONTEXT,
            ],
            threshold=0.95, async_mode=False,
        )
        assert_test(dataset.test_cases[0], [metric], run_async=False)
