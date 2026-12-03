"""Build and close provider clients at the process boundary."""

from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass

import httpx
from google.genai import Client
from google.genai.types import HttpOptions, HttpRetryOptions
from langchain_google_genai import ChatGoogleGenerativeAI

from .model_config import GOOGLE_THINKING_LEVEL, ModelConfig, ModelConfigurationError, model_key
from .models import ChatAnswerModel, GoogleChat, GoogleEmbedder, GroqChat, StructuredChat
from .operational_telemetry import OperationalTelemetry

_GOOGLE_URL = "https://generativelanguage.googleapis.com"


@dataclass(frozen=True, slots=True)
class ModelResources:
    """Model capabilities owned by an API or worker lifespan."""

    embedder: GoogleEmbedder
    model: ChatAnswerModel | None


@contextmanager
def open_groq_chat(config: ModelConfig, environment: Mapping[str, str]) -> Iterator[GroqChat]:
    """Open a Groq chat transport with a configured model and service key."""
    if config.groq_chat is None:
        raise ModelConfigurationError("Missing Groq chat model")
    key = model_key(environment, "GROQ_API_KEY")
    with httpx.Client(
        headers={"Authorization": f"Bearer {key.get_secret_value()}", "Accept-Encoding": "identity"},
        trust_env=False,
    ) as client:
        yield GroqChat(client, config.groq_chat, config.max_output_tokens)


@contextmanager
def open_google_chat(config: ModelConfig, environment: Mapping[str, str]) -> Iterator[GoogleChat]:
    """Open a schema-capable Gemini chat transport."""
    key = model_key(environment, "GOOGLE_API_KEY")
    google = ChatGoogleGenerativeAI(
        model=config.google_chat, api_key=key, vertexai=False,
        client_options=_GOOGLE_URL, api_version="v1beta", cache=False, retries=1,
        max_tokens=config.max_output_tokens, temperature=None, thinking_level=GOOGLE_THINKING_LEVEL,
        client_args={"trust_env": False},
    )
    try:
        yield GoogleChat(google)
    finally:
        google.client.close()


@asynccontextmanager
async def open_document_model(config: ModelConfig, environment: Mapping[str, str]) -> AsyncIterator[ChatGoogleGenerativeAI]:
    """Own the native agent model and close both asynchronous and synchronous clients."""
    with open_google_chat(config, environment) as transport:
        try:
            yield transport.model
        finally:
            await transport.model.client.aio.aclose()


@contextmanager
def open_model_resources(
    config: ModelConfig, environment: Mapping[str, str], *, chat: bool,
    telemetry: OperationalTelemetry | None = None,
) -> Iterator[ModelResources]:
    """Create only the provider capabilities the process uses and release them on exit."""
    key = model_key(environment, "GOOGLE_API_KEY")
    with ExitStack() as stack:
        fallback = stack.enter_context(open_groq_chat(config, environment)) if chat and config.groq_chat else None
        options = HttpOptions(
            base_url=_GOOGLE_URL, api_version="v1beta",
            client_args={"trust_env": False}, async_client_args={"trust_env": False},
            retry_options=HttpRetryOptions(attempts=1),
        )
        embedding_client = stack.enter_context(
            Client(vertexai=False, api_key=key.get_secret_value(), http_options=options)
        )
        model = None
        if chat:
            google = stack.enter_context(open_google_chat(config, environment))
            model = ChatAnswerModel(StructuredChat(google, config, fallback=fallback))
        yield ModelResources(GoogleEmbedder(embedding_client, config, telemetry=telemetry), model)
