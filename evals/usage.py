"""Content-free model usage and explicit operator-priced evaluation costs."""

from dataclasses import dataclass
from decimal import Decimal
from threading import Lock

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import LLMResult


@dataclass(frozen=True)
class TokenPrice:
    """USD per million input/output tokens from an operator-supplied pricing revision."""

    input_usd: Decimal
    output_usd: Decimal
    revision: str

    def __post_init__(self) -> None:
        from re import fullmatch

        if any(not value.is_finite() or value < 0 for value in (self.input_usd, self.output_usd)):
            raise ValueError("Invalid token price")
        if not fullmatch(r"[A-Za-z0-9_.-]{1,64}", self.revision):
            raise ValueError("Invalid pricing revision")


class UsageLedger(BaseCallbackHandler):
    """Retain numeric usage only; no model messages, prompts, errors or tool arguments."""

    def __init__(self, price: TokenPrice | None = None) -> None:
        """Inject optional verified pricing; unknown usage or price remains unknown."""
        self._lock = Lock()
        self._price = price
        self.reset()

    def reset(self) -> None:
        """Start a fresh case measurement after earlier API work has drained."""
        with self._lock:
            self._input = self._output = self._calls = 0
            self._unknown = False

    def on_llm_end(self, response: LLMResult, **kwargs: object) -> None:
        """Read only nonnegative integer token counts from the provider callback."""
        with self._lock:
            for group in response.generations:
                for generation in group:
                    self._calls += 1
                    usage = getattr(getattr(generation, "message", None), "usage_metadata", None)
                    if not isinstance(usage, dict) or any(type(usage.get(key)) is not int or usage[key] < 0
                                                         for key in ("input_tokens", "output_tokens")):
                        self._unknown = True
                        continue
                    self._input += usage["input_tokens"]
                    self._output += usage["output_tokens"]

    def on_llm_error(self, error: BaseException, **kwargs: object) -> None:
        """Record unknown usage on failure without retaining any exception text."""
        with self._lock:
            self._unknown = True

    def tokens(self) -> tuple[int, int] | None:
        """Return measured tokens only when every model response reported usage."""
        with self._lock:
            return None if self._unknown or not self._calls else (self._input, self._output)

    def cost(self) -> Decimal | None:
        """Compute cost only from complete reported usage and explicit prices."""
        tokens = self.tokens()
        if tokens is None or self._price is None:
            return None
        return (tokens[0] * self._price.input_usd + tokens[1] * self._price.output_usd) / Decimal(1_000_000)
