import pytest

from paper_trading.alpaca_execution import (
    ALLOWED_PAIRS, AlpacaExecutionDisabled, AlpacaExecutionError,
    AlpacaPaperExecutionClient, _client_order_id,
)


def _env(monkeypatch, **overrides):
    values = {
        "ALPACA_PAPER_ONLY": "true",
        "ALPACA_LIVE_ENABLED": "false",
        "ALPACA_EXECUTION_ENABLED": "true",
        "ALPACA_BASE_URL": "https://paper-api.alpaca.markets",
        "ALPACA_API_KEY": "paper-key",
        "ALPACA_API_SECRET": "paper-secret",
    }
    values.update(overrides)
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def test_execution_is_disabled_by_default(monkeypatch):
    _env(monkeypatch)
    monkeypatch.delenv("ALPACA_EXECUTION_ENABLED")
    with pytest.raises(AlpacaExecutionDisabled):
        AlpacaPaperExecutionClient()


def test_live_endpoint_is_rejected(monkeypatch):
    _env(monkeypatch, ALPACA_BASE_URL="https://api.alpaca.markets")
    with pytest.raises(AlpacaExecutionDisabled):
        AlpacaPaperExecutionClient()


def test_live_flag_must_be_false(monkeypatch):
    _env(monkeypatch, ALPACA_LIVE_ENABLED="true")
    with pytest.raises(AlpacaExecutionDisabled):
        AlpacaPaperExecutionClient()


def test_only_initial_crypto_allowlist_is_supported():
    assert ALLOWED_PAIRS == {"BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD"}


def test_client_order_id_is_stable_and_bounded():
    first = _client_order_id("autopilot:entry:BTC/USD:" + "x" * 80)
    second = _client_order_id("autopilot:entry:BTC/USD:" + "x" * 80)
    assert first == second
    assert len(first) <= 48


@pytest.mark.asyncio
async def test_disallowed_pair_never_submits(monkeypatch):
    _env(monkeypatch)
    client = AlpacaPaperExecutionClient()
    with pytest.raises(AlpacaExecutionError, match="allowlist"):
        await client.submit_market_order(
            pair="XAU/USD", side="buy", quantity="0.01", client_order_id="gold-entry-1"
        )
