"""Read-only Alpaca market-data adapter for supported US equities and crypto.

This adapter intentionally exposes market-data GETs only. It cannot submit,
replace, or cancel orders. Execution remains the local paper simulator until a
separate, reviewed paper-execution integration is implemented.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx


TRADING_URL = "https://paper-api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets"
CRYPTO_BASES = frozenset({"BTC", "ETH", "SOL", "XRP", "DOGE", "LTC", "BCH", "AVAX", "LINK"})


class AlpacaMarketDataError(RuntimeError):
    """Alpaca market data is unavailable or unusable."""


def _utc_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError):
        return None


class AlpacaMarketData:
    """Market-data contract compatible with Vantage Point's paper supervisor."""

    def __init__(self, *, timeout: float = 12.0) -> None:
        if os.getenv("ALPACA_PAPER_ONLY", "").strip().lower() != "true":
            raise AlpacaMarketDataError("ALPACA_PAPER_ONLY=true is required.")
        if os.getenv("ALPACA_LIVE_ENABLED", "").strip().lower() != "false":
            raise AlpacaMarketDataError("ALPACA_LIVE_ENABLED=false is required.")
        self.trading_url = os.getenv("ALPACA_BASE_URL", "").strip().rstrip("/")
        self.data_url = os.getenv("ALPACA_DATA_URL", DATA_URL).strip().rstrip("/")
        if self.trading_url != TRADING_URL or self.data_url != DATA_URL:
            raise AlpacaMarketDataError("Alpaca paper and market-data endpoints failed safety validation.")
        key = os.getenv("ALPACA_API_KEY", "").strip()
        secret = os.getenv("ALPACA_API_SECRET", "").strip()
        if not key or not secret:
            raise AlpacaMarketDataError("Alpaca API credentials are not configured.")
        self.headers = {
            "APCA-API-KEY-ID": key,
            "APCA-API-SECRET-KEY": secret,
            "Accept": "application/json",
        }
        self.timeout = timeout
        self._equity_symbols = {
            item.strip().upper()
            for item in os.getenv("ALPACA_EQUITY_SYMBOLS", "").split(",")
            if item.strip()
        }

    @staticmethod
    def _normalize_pair(pair: str) -> tuple[str, str, str]:
        normalized = str(pair).strip().upper()
        base, separator, quote = normalized.partition("/")
        if not separator or not base.isalnum() or quote != "USD" or base == quote:
            raise AlpacaMarketDataError("Alpaca instruments must use BASE/USD notation.")
        asset_class = "crypto" if base in CRYPTO_BASES else "us_equity"
        return normalized, base, asset_class

    def supports_pair(self, pair: str) -> bool:
        try:
            _, base, asset_class = self._normalize_pair(pair)
        except AlpacaMarketDataError:
            return False
        return base in CRYPTO_BASES if asset_class == "crypto" else base in self._equity_symbols

    async def _get(self, url: str, params: dict | None = None) -> Any:
        try:
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False) as client:
                response = await client.get(url, headers=self.headers, params=params)
        except httpx.HTTPError as exc:
            raise AlpacaMarketDataError("Alpaca market-data request failed.") from exc
        if response.is_redirect:
            raise AlpacaMarketDataError("Alpaca redirected a market-data request; it was stopped.")
        if response.status_code >= 400:
            raise AlpacaMarketDataError(f"Alpaca market-data request returned HTTP {response.status_code}.")
        try:
            return response.json()
        except ValueError as exc:
            raise AlpacaMarketDataError("Alpaca returned a non-JSON market-data response.") from exc

    async def get_ticker(self, pair: str) -> dict[str, Any]:
        normalized, symbol, asset_class = self._normalize_pair(pair)
        if not self.supports_pair(normalized):
            raise AlpacaMarketDataError(f"{normalized} is not enabled in ALPACA_EQUITY_SYMBOLS or the supported crypto set.")
        if asset_class == "crypto":
            payload = await self._get(
                f"{self.data_url}/v1beta3/crypto/us/latest/quotes",
                {"symbols": normalized},
            )
            quote = (payload.get("quotes") or {}).get(normalized)
        else:
            payload = await self._get(f"{self.data_url}/v2/stocks/{symbol}/quotes/latest")
            quote = payload.get("quote")
        if not isinstance(quote, dict):
            raise AlpacaMarketDataError(f"Alpaca returned no latest quote for {normalized}.")
        bid = float(quote.get("bp", quote.get("bid_price", 0)) or 0)
        ask = float(quote.get("ap", quote.get("ask_price", 0)) or 0)
        if bid <= 0 or ask < bid:
            raise AlpacaMarketDataError(f"Alpaca returned an invalid bid/ask for {normalized}.")
        last = (bid + ask) / 2
        timestamp = _utc_timestamp(quote.get("t") or quote.get("timestamp"))
        if timestamp is None:
            raise AlpacaMarketDataError(f"Alpaca returned a quote without a timestamp for {normalized}.")
        observed_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        quote_age = (datetime.now(timezone.utc) - observed_at).total_seconds()
        if quote_age > 60 or quote_age < -5:
            raise AlpacaMarketDataError(
                f"Alpaca returned a stale or future-dated quote for {normalized}."
            )
        return {
            "pair": normalized, "bid": bid, "ask": ask, "last": last,
            "high_24h": last, "low_24h": last, "volume_24h": 0.0,
            "open": last, "change_percent": 0.0, "timestamp": timestamp,
            "source": "alpaca_read_only",
        }

    async def _aggregate_hourly_from_15m(
        self, normalized: str, symbol: str, asset_class: str,
        start: datetime, end: datetime,
    ) -> list[dict[str, Any]]:
        """Build H1 bars only from four contiguous completed M15 bars."""
        if asset_class != "crypto":
            return []
        params_base = {
            "timeframe": "15Min",
            "start": start.isoformat().replace("+00:00", "Z"),
            "end": end.isoformat().replace("+00:00", "Z"),
            "limit": 1000,
            "sort": "asc",
            "symbols": normalized,
        }
        url = f"{self.data_url}/v1beta3/crypto/us/bars"
        raw_bars: list[dict[str, Any]] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        for _ in range(20):
            params = dict(params_base)
            if page_token:
                params["page_token"] = page_token
            payload = await self._get(url, params)
            page_bars = (payload.get("bars") or {}).get(normalized, [])
            if not isinstance(page_bars, list):
                raise AlpacaMarketDataError(
                    f"Alpaca returned invalid M15 fallback history for {normalized}."
                )
            raw_bars.extend(page_bars)
            next_token = payload.get("next_page_token")
            if not next_token:
                break
            next_token = str(next_token)
            if next_token in seen_tokens:
                raise AlpacaMarketDataError(
                    f"Alpaca repeated an M15 fallback pagination token for {normalized}."
                )
            seen_tokens.add(next_token)
            page_token = next_token
        else:
            raise AlpacaMarketDataError(
                f"Alpaca M15 fallback history exceeded the pagination safety limit for {normalized}."
            )

        groups: dict[int, dict[int, dict[str, Any]]] = {}
        for bar in raw_bars:
            try:
                stamp = int(datetime.fromisoformat(
                    str(bar["t"]).replace("Z", "+00:00")
                ).timestamp())
                opened, high, low, close = (float(bar[k]) for k in ("o", "h", "l", "c"))
                if min(opened, high, low, close) <= 0 or high < max(opened, close, low) or low > min(opened, close, high):
                    continue
                hour_start = stamp - (stamp % 3600)
                slot = (stamp - hour_start) // 900
                if slot not in (0, 1, 2, 3) or stamp != hour_start + slot * 900:
                    continue
                groups.setdefault(hour_start, {})[slot] = {
                    "timestamp": stamp, "open": opened, "high": high,
                    "low": low, "close": close,
                    "volume": float(bar.get("v") or 0),
                }
            except (KeyError, TypeError, ValueError, OverflowError):
                continue

        hourly = []
        for hour_start, parts in sorted(groups.items()):
            if set(parts) != {0, 1, 2, 3}:
                continue
            ordered = [parts[index] for index in range(4)]
            hourly.append({
                "timestamp": hour_start,
                "open": ordered[0]["open"],
                "high": max(item["high"] for item in ordered),
                "low": min(item["low"] for item in ordered),
                "close": ordered[-1]["close"],
                "vwap": sum(item["close"] * item["volume"] for item in ordered)
                        / max(sum(item["volume"] for item in ordered), 1e-12),
                "volume": sum(item["volume"] for item in ordered),
                "source": "alpaca_m15_aggregated_h1",
            })
        return hourly

    async def get_ohlc(self, pair: str, interval: int = 15) -> list[dict[str, Any]]:
        normalized, symbol, asset_class = self._normalize_pair(pair)
        if not self.supports_pair(normalized):
            raise AlpacaMarketDataError(f"{normalized} is not enabled for Alpaca market data.")
        timeframe = {1: "1Min", 5: "5Min", 15: "15Min", 30: "30Min", 60: "1Hour"}.get(int(interval), "15Min")
        # Alpaca's bars endpoints default the start of an omitted range to
        # the beginning of the current UTC day. That is far too short for the
        # momentum indicators, especially for hourly bars. Request a deliberate
        # historical window and follow every page token rather than assuming
        # that limit is the total number of available bars.
        lookback_days = {
            "1Min": 3,
            "5Min": 10,
            "15Min": 20,
            "30Min": 30,
            "1Hour": 60,
        }[timeframe]
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=lookback_days)
        base_params = {
            "timeframe": timeframe,
            "start": start.isoformat().replace("+00:00", "Z"),
            "end": end.isoformat().replace("+00:00", "Z"),
            "limit": 1000,
            "sort": "asc",
        }
        if asset_class == "crypto":
            url = f"{self.data_url}/v1beta3/crypto/us/bars"
            base_params["symbols"] = normalized
        else:
            url = f"{self.data_url}/v2/stocks/{symbol}/bars"
            base_params["feed"] = "iex"

        raw_bars: list[dict[str, Any]] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        for _ in range(20):
            params = dict(base_params)
            if page_token:
                params["page_token"] = page_token
            payload = await self._get(url, params)
            page_bars = (
                (payload.get("bars") or {}).get(normalized, [])
                if asset_class == "crypto"
                else payload.get("bars", [])
            )
            if not isinstance(page_bars, list):
                raise AlpacaMarketDataError(f"Alpaca returned invalid candle history for {normalized}.")
            raw_bars.extend(page_bars)
            next_token = payload.get("next_page_token")
            if not next_token:
                break
            next_token = str(next_token)
            if next_token in seen_tokens:
                raise AlpacaMarketDataError(f"Alpaca repeated a pagination token for {normalized}.")
            seen_tokens.add(next_token)
            page_token = next_token
        else:
            raise AlpacaMarketDataError(f"Alpaca candle history exceeded the pagination safety limit for {normalized}.")
        candles = []
        for bar in raw_bars:
            try:
                opened, high, low, close = (float(bar[k]) for k in ("o", "h", "l", "c"))
                if min(opened, high, low, close) <= 0 or high < max(opened, close, low) or low > min(opened, close, high):
                    continue
                candles.append({
                    "timestamp": int(datetime.fromisoformat(str(bar["t"]).replace("Z", "+00:00")).timestamp()),
                    "open": opened, "high": high, "low": low, "close": close,
                    "vwap": float(bar.get("vw") or close), "volume": float(bar.get("v") or 0),
                })
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        if len(candles) < 50 and timeframe == "1Hour" and asset_class == "crypto":
            aggregated = await self._aggregate_hourly_from_15m(
                normalized, symbol, asset_class, start, end
            )
            if len(aggregated) >= 50:
                return aggregated
            raise AlpacaMarketDataError(
                f"Alpaca returned {len(candles)} valid H1 candles and "
                f"{len(aggregated)} complete H1 candles aggregated from M15 for {normalized}; "
                "at least 50 are required."
            )
        if len(candles) < 50:
            raise AlpacaMarketDataError(
                f"Alpaca returned {len(candles)} valid {timeframe} candles for {normalized}; at least 50 are required."
            )
        return candles
