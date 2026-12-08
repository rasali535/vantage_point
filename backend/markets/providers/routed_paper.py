"""Strict symbol-aware market-data routing for paper trading.

XAU/USD is served by Exness only. All enabled non-gold instruments are served
by Alpaca only. Provider failures are propagated; there is no cross-provider
fallback.
"""
from __future__ import annotations

from typing import Any

from markets.providers.alpaca_market_data import AlpacaMarketData, AlpacaMarketDataError
from markets.providers.exness_paper import ExnessPaperMarketData


GOLD_PAIR = "XAU/USD"


class RoutedPaperMarketData:
    """Route the sole Exness instrument and Alpaca-supported instruments."""

    def __init__(self, *, exness: Any | None = None, alpaca: Any | None = None) -> None:
        self._exness = exness or ExnessPaperMarketData()
        self._alpaca = alpaca

    def _alpaca_provider(self):
        if self._alpaca is None:
            self._alpaca = AlpacaMarketData()
        return self._alpaca

    def provider_for(self, pair: str):
        normalized = str(pair).strip().upper()
        if normalized == GOLD_PAIR:
            return self._exness
        alpaca = self._alpaca_provider()
        if alpaca.supports_pair(normalized):
            return alpaca
        raise AlpacaMarketDataError(
            f"{normalized} is not enabled: only XAU/USD uses Exness; other enabled assets must be on Alpaca."
        )

    def supports_pair(self, pair: str) -> bool:
        normalized = str(pair).strip().upper()
        if normalized == GOLD_PAIR:
            return True
        try:
            return bool(self._alpaca_provider().supports_pair(normalized))
        except Exception:
            return False

    async def get_ticker(self, pair: str) -> dict[str, Any]:
        return await self.provider_for(pair).get_ticker(pair)

    async def get_ohlc(self, pair: str, interval: int = 15) -> list[dict[str, Any]]:
        return await self.provider_for(pair).get_ohlc(pair, interval=interval)
