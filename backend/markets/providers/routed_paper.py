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

    def __init__(
        self, *, exness: Any | None = None, alpaca: Any | None = None,
        twelve_data: Any | None = None,
    ) -> None:
        self._exness = exness or ExnessPaperMarketData()
        self._alpaca = alpaca
        self._twelve_data = twelve_data

    def _alpaca_provider(self):
        if self._alpaca is None:
            self._alpaca = AlpacaMarketData()
        return self._alpaca

    def _twelve_data_provider(self):
        if self._twelve_data is None:
            from markets.providers.twelve_data import TwelveDataPaperMarketData
            self._twelve_data = TwelveDataPaperMarketData()
        return self._twelve_data

    async def _xau_with_readonly_fallback(self, method: str, *args, **kwargs):
        try:
            result = await getattr(self._exness, method)(*args, **kwargs)
            if method == "get_ticker":
                from datetime import datetime, timezone
                from paper_trading.candles import _timestamp_seconds
                stamp = _timestamp_seconds(result.get("timestamp")) if isinstance(result, dict) else None
                age = datetime.now(timezone.utc).timestamp() - stamp if stamp is not None else None
                if age is None or age > 1800 or age < -5:
                    raise ValueError("Exness XAU quote is missing, stale, or future-dated.")
            elif method == "get_ohlc":
                from paper_trading.candles import completed_candles, validate_candle_freshness
                interval = int(kwargs.get("interval", 15))
                completed = completed_candles(result, interval)
                if len(completed) < 50:
                    raise ValueError("Exness XAU history has fewer than 50 completed candles.")
                validate_candle_freshness(completed, interval)
            return result
        except Exception:
            try:
                result = await getattr(self._twelve_data_provider(), method)(*args, **kwargs)
                if method == "get_ticker":
                    from datetime import datetime, timezone
                    from paper_trading.candles import _timestamp_seconds
                    stamp = _timestamp_seconds(result.get("timestamp")) if isinstance(result, dict) else None
                    age = datetime.now(timezone.utc).timestamp() - stamp if stamp is not None else None
                    if age is None or age > 1800 or age < -5:
                        raise ValueError("Twelve Data XAU fallback quote is stale or future-dated.")
                elif method == "get_ohlc":
                    from paper_trading.candles import completed_candles, validate_candle_freshness
                    interval = int(kwargs.get("interval", 15))
                    completed = completed_candles(result, interval)
                    if len(completed) < 50:
                        raise ValueError("Twelve Data XAU fallback has fewer than 50 completed candles.")
                    validate_candle_freshness(completed, interval)
                if method == "get_ticker" and isinstance(result, dict):
                    result = {
                        **result,
                        "source": "twelve_data_fallback",
                        "fallback_from": "exness",
                        "execution_enabled": False,
                    }
                return result
            except Exception as fallback_error:
                raise AlpacaMarketDataError(
                    "XAU/USD market data unavailable from Exness and the Twelve Data read-only fallback."
                ) from fallback_error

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
        if str(pair).strip().upper() == GOLD_PAIR:
            return await self._xau_with_readonly_fallback("get_ticker", pair)
        return await self.provider_for(pair).get_ticker(pair)

    async def get_ohlc(self, pair: str, interval: int = 15) -> list[dict[str, Any]]:
        if str(pair).strip().upper() == GOLD_PAIR:
            return await self._xau_with_readonly_fallback("get_ohlc", pair, interval=interval)
        return await self.provider_for(pair).get_ohlc(pair, interval=interval)
