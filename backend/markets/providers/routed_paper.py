"""Strict symbol-aware market-data routing for paper trading.

XAU/USD is served by Exness only. All enabled non-gold instruments are served
by Alpaca only. Provider failures are propagated; there is no cross-provider
fallback.
"""
from __future__ import annotations

from typing import Any
import os

from markets.providers.alpaca_market_data import AlpacaMarketData, AlpacaMarketDataError, CRYPTO_BASES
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
        """Check the configured allowlist without requiring API credentials.

        This method is used while building the scan universe, so it must be
        deterministic in CI and before credentials are loaded. Actual provider
        construction and credential validation happen only when data is fetched.
        """
        normalized = str(pair).strip().upper()
        if normalized == GOLD_PAIR:
            return True
        try:
            _, base, asset_class = AlpacaMarketData._normalize_pair(normalized)
        except AlpacaMarketDataError:
            return False
        if asset_class == "crypto":
            return base in CRYPTO_BASES
        equity_symbols = {
            item.strip().upper()
            for item in os.getenv("ALPACA_EQUITY_SYMBOLS", "").split(",")
            if item.strip()
        }
        return base in equity_symbols

    async def get_ticker(self, pair: str) -> dict[str, Any]:
        return await self.provider_for(pair).get_ticker(pair)

    async def get_ohlc(self, pair: str, interval: int = 15) -> list[dict[str, Any]]:
        return await self.provider_for(pair).get_ohlc(pair, interval=interval)
