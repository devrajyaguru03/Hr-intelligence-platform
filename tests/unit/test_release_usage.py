"""Provider usage is numeric, per case, and unknown when incomplete."""

from decimal import Decimal

from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult
import pytest

from evals.usage import TokenPrice, UsageLedger


def response(input_tokens: int, output_tokens: int) -> LLMResult:
    """Return synthetic provider usage with a private text marker."""
    return LLMResult(generations=[[ChatGeneration(message=AIMessage(content="private marker",
        usage_metadata={"input_tokens": input_tokens, "output_tokens": output_tokens,
                        "total_tokens": input_tokens + output_tokens}))]])


def test_cost_requires_complete_usage_and_explicit_price() -> None:
    ledger = UsageLedger(TokenPrice(Decimal("1"), Decimal("2"), "synthetic-v1"))
    assert ledger.cost() is None
    ledger.on_llm_end(response(100, 50))
    assert ledger.tokens() == (100, 50)
    assert ledger.cost() == Decimal("0.0002")
    assert "private marker" not in repr(vars(ledger))
    ledger.on_llm_error(RuntimeError("private error"))
    assert ledger.cost() is None and ledger.tokens() is None
    ledger.reset()
    assert ledger.tokens() is None


def test_unpriced_usage_remains_known_but_cost_unknown() -> None:
    ledger = UsageLedger()
    ledger.on_llm_end(response(10, 5))
    assert ledger.tokens() == (10, 5) and ledger.cost() is None


@pytest.mark.parametrize("price", [Decimal("-1"), Decimal("NaN"), Decimal("Infinity")])
def test_invalid_prices_rejected(price: Decimal) -> None:
    with pytest.raises(ValueError):
        TokenPrice(price, Decimal("1"), "synthetic-v1")
