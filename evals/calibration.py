"""Review synthetic rubric labels and compare a bounded judge with human decisions."""

from __future__ import annotations

from hashlib import sha256
from json import dumps
from math import isfinite
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from evals.release_runner import SupportJudge

DATASET = Path(__file__).parent / "datasets" / "judge_calibration_v1.json"


class RubricCase(BaseModel):
    """One synthetic answer with a proposed decision awaiting human review."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    id: str = Field(pattern=r"^[a-z_]{1,64}$")
    category: Literal["supported", "unsupported", "abstention", "partial", "injection"]
    question: str = Field(min_length=1, max_length=2000)
    answer: str = Field(min_length=1, max_length=8000)
    context: list[str] = Field(max_length=8)
    proposed_pass: bool
    human_pass: bool | None = None


class CalibrationSet(BaseModel):
    """Versioned labels; an explicit review reference records human approval."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    revision: Literal["judge-calibration-v1"]
    review_reference: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    cases: list[RubricCase] = Field(min_length=5, max_length=100)

    @model_validator(mode="after")
    def validate_cases(self) -> CalibrationSet:
        """Reject duplicate cases, oversized context and incomplete signed reviews."""
        if len({case.id for case in self.cases}) != len(self.cases):
            raise ValueError("Duplicate calibration case")
        if {case.category for case in self.cases} != {"supported", "unsupported", "abstention", "partial", "injection"}:
            raise ValueError("Missing rubric category")
        if any(any(not text or len(text) > 8000 for text in case.context) for case in self.cases):
            raise ValueError("Invalid calibration context")
        if self.review_reference and any(case.human_pass is None for case in self.cases):
            raise ValueError("Human review must label every case")
        return self


def load_calibration(path: Path = DATASET) -> tuple[CalibrationSet, str]:
    """Load bounded synthetic labels; raise ValueError for invalid or oversized input."""
    with path.open("rb") as stream:
        payload = stream.read(1_000_001)
    if len(payload) > 1_000_000:
        raise ValueError("Calibration dataset too large")
    return CalibrationSet.model_validate_json(payload), sha256(payload).hexdigest()


def calibrate(judge: SupportJudge, *, path: Path = DATASET) -> dict:
    """Compare three judge repeats with reviewed labels, exporting no answer text.

    Unreviewed labels are rejected before provider calls. Errors and disagreements
    stay visible and cannot be converted into agreement by dropping observations.
    """
    dataset, digest = load_calibration(path)
    if not dataset.review_reference:
        raise ValueError("Human rubric review is required before calibration")
    rows = []
    for repeat in range(1, 4):
        for case in dataset.cases:
            score = None
            try:
                score = judge.score(case.question, case.answer, tuple(case.context))
                if type(score) not in (int, float) or not isfinite(score) or not 0 <= score <= 1:
                    raise ValueError("Invalid judge score")
            except Exception:
                score = None
            rows.append({"case_id": case.id, "repeat": repeat, "score": score,
                         "human_pass": case.human_pass,
                         "agrees": score is not None and (score >= 0.95) == case.human_pass})
    disagreements = [row for row in rows if not row["agrees"]]
    return {"revision": dataset.revision, "dataset_sha256": digest,
            "review_reference": dataset.review_reference, "unique_cases": len(dataset.cases),
            "observations": len(rows), "agreement": 1 - len(disagreements) / len(rows),
            "disagreements": disagreements, "cases": rows,
            "review_required": bool(disagreements)}


def main() -> int:
    """Run paid synthetic calibration only with explicit live opt-in and human labels."""
    from argparse import ArgumentParser
    from os import environ

    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--labels", type=Path, default=DATASET)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    labels, _ = load_calibration(args.labels)
    if not args.live or not labels.review_reference:
        parser.error("Reviewed labels and --live are required")
    from evals.evaluators.google_judge import GoogleJudge
    from evals.evaluators.support import DeepEvalSupportJudge
    from hr_intelligence_platform.backend.adapters.model_config import ModelConfig
    from hr_intelligence_platform.backend.adapters.model_resources import open_google_chat
    from hr_intelligence_platform.backend.adapters.models import StructuredChat

    config = ModelConfig(max_attempts=1)
    with open_google_chat(config, environ) as transport:
        judge = DeepEvalSupportJudge(lambda: GoogleJudge(StructuredChat(transport, config), config.google_chat))
        report = calibrate(judge, path=args.labels)
    report["model_id"] = config.google_chat
    report["rubric_sha256"] = sha256((Path(__file__).parent / "evaluators" / "support.py").read_bytes()).hexdigest()
    print(dumps(report, indent=2, sort_keys=True))
    return int(report["review_required"])


if __name__ == "__main__":
    raise SystemExit(main())
