"""Exercise model adapters with fake provider responses and optional LangSmith export."""

from argparse import ArgumentParser
from collections.abc import Callable
from datetime import UTC, datetime
from json import dumps
from os import environ
from uuid import UUID, uuid4

import httpx
from google.genai import Client
from google.genai.types import HttpOptions
from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import SecretStr

from .adapters.model_config import GOOGLE_THINKING_LEVEL, ModelConfig, ModelConfigurationError
from .adapters.models import ChatAnswerModel, GoogleChat, GoogleEmbedder, GroqChat, StructuredChat
from .adapters.telemetry import Model, ModelSpan, ModelTrace, Outcome, Provider, Step, export_model_trace
from .domain.evidence import DocumentEvidence
from .domain.errors import ProviderUnavailable

_QUESTION = "How many annual leave days does Northstar offer?"
_EXCERPT = "The fictional Northstar leave policy provides 18 annual leave days."
_TEST_KEY = "synthetic-poc-placeholder"


class _Scenario:
    def __init__(self, config: ModelConfig) -> None:
        self._config = config
        self._steps: list[ModelSpan] = []
        self._attempts: list[ModelSpan] = []
        self._stage: Step = "route"

    def run(self) -> ModelTrace:
        started = datetime.now(UTC)
        transport = httpx.MockTransport(self._respond)
        args = {"transport": transport, "trust_env": False}
        chat = ChatGoogleGenerativeAI(
            model=self._config.google_chat, api_key=SecretStr(_TEST_KEY), vertexai=False,
            client_options="https://generativelanguage.googleapis.com", client_args=args,
            api_version="v1beta", retries=1, cache=False, max_tokens=self._config.max_output_tokens,
            thinking_level=GOOGLE_THINKING_LEVEL,
        )
        outcome: Outcome = "unavailable"
        try:
            with (
                Client(vertexai=False, api_key=_TEST_KEY, http_options=HttpOptions(
                    base_url="https://generativelanguage.googleapis.com", client_args=args,
                )) as google,
                httpx.Client(transport=transport, trust_env=False) as groq,
            ):
                model = ChatAnswerModel(StructuredChat(
                    GoogleChat(chat), self._config,
                    fallback=GroqChat(groq, "openai/gpt-oss-20b", self._config.max_output_tokens),
                ))
                embedder = GoogleEmbedder(google, self._config)
                profile = self._config.profile("synthetic-poc-v1")
                evidence = DocumentEvidence(
                    document_id=UUID(int=1), document_version_id=UUID(int=2),
                    chunk_id=UUID(int=3), page=1, excerpt=_EXCERPT,
                )
                self._step("route", lambda: model.route(_QUESTION))
                self._step("embed_documents", lambda: embedder.embed(profile, (_EXCERPT,)))
                self._step("embed_query", lambda: embedder.embed_query(profile, _QUESTION))
                self._step("synthesize", lambda: model.synthesize(_QUESTION, (evidence,), ()))
                outcome = "complete"
        except ProviderUnavailable:
            pass  # The failing stage is recorded with a safe outcome.
        finally:
            chat.client.close()
        return ModelTrace(uuid4(), started, datetime.now(UTC), outcome, tuple(self._steps))

    def _step(self, stage: Step, call: Callable[[], object]) -> None:
        self._stage = stage
        self._attempts = []
        start = datetime.now(UTC)
        outcome: Outcome = "unavailable"
        try:
            call()
            outcome = "complete"
        finally:
            self._steps.append(ModelSpan(
                stage, start, datetime.now(UTC), outcome, children=tuple(self._attempts),
            ))

    def _respond(self, request: httpx.Request) -> httpx.Response:
        start = datetime.now(UTC)
        if request.url.host == "api.groq.com" and self._stage == "route":
            provider: Provider = "groq"
            model: Model = "openai/gpt-oss-20b"
            outcome: Outcome = "complete"
            response = httpx.Response(200, json={"choices": [{
                "finish_reason": "stop", "message": {"content": '{"route":"document"}'},
            }]})
        elif request.url.host == "generativelanguage.googleapis.com":
            provider = "google"
            model, outcome, response = self._google_response()
        else:
            raise AssertionError("Unexpected synthetic provider request")

        self._attempts.append(ModelSpan(
            "provider_attempt", start, datetime.now(UTC), outcome, provider, model,
        ))
        return response

    def _google_response(self) -> tuple[Model, Outcome, httpx.Response]:
        if self._stage == "route":
            return self._config.google_chat, "daily_quota", httpx.Response(429, json={"error": {
                "code": 429, "status": "RESOURCE_EXHAUSTED", "details": [{
                    "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                    "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel"}],
                }],
            }})
        if self._stage == "synthesize":
            return self._config.google_chat, "complete", httpx.Response(200, json={"candidates": [{
                "finishReason": "STOP", "content": {"role": "model", "parts": [{
                    "text": dumps({"answer": "Northstar offers 18 annual leave days."}),
                }]},
            }]})
        return "gemini-embedding-001", "complete", httpx.Response(200, json={
            "embeddings": [{"values": [1.0] * self._config.dimensions}],
        })


def run_model_poc() -> ModelTrace:
    """Run the adapter demonstration without contacting model providers."""
    return _Scenario(ModelConfig()).run()


def main() -> int:
    """Run the POC and optionally export its metadata to LangSmith."""
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--export", action="store_true", help="Send the synthetic metadata to LangSmith")
    args = parser.parse_args()
    trace = run_model_poc()
    print(f"POC {trace.run_id} ({trace.outcome})")
    for step in trace.steps:
        attempts = ", ".join(f"{child.provider}: {child.outcome}" for child in step.children)
        print(f"  {step.name}: {attempts}")
    if args.export:
        try:
            exported = export_model_trace(trace, environ)
        except ModelConfigurationError as error:
            print(str(error))
            return 1
        print("Trace sent to LangSmith." if exported else "LangSmith export failed.")
        if not exported:
            return 1
    return int(trace.outcome != "complete")


if __name__ == "__main__":
    raise SystemExit(main())
