"""Guarded Alpaca paper-order adapter.

This adapter is deliberately separate from the MongoDB simulator. It supports
only explicitly allowlisted USD crypto pairs and the Alpaca paper endpoint.
Callers must supply a risk-approved quantity and stable idempotency key.
"""
from __future__ import annotations

import hashlib
import os
import re
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from urllib.parse import quote

import httpx

PAPER_URL = "https://paper-api.alpaca.markets"
ALLOWED_PAIRS = frozenset({"BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD"})

TERMINAL_ORDER_STATUSES = frozenset({
    "filled", "canceled", "cancelled", "expired", "rejected", "replaced",
})


def is_active_alpaca_order(order: dict) -> bool:
    """Unknown/non-terminal broker statuses are treated as active for risk purposes."""
    status = str(order.get("status") or "").strip().lower()
    return bool(status) and status not in TERMINAL_ORDER_STATUSES


def normalize_alpaca_symbol(symbol: str) -> str:
    """Normalize broker symbols (BTCUSD) and strategy pairs (BTC/USD)."""
    raw = str(symbol or "").strip().upper().replace("-", "/")
    if raw in ALLOWED_PAIRS:
        return raw
    compact = raw.replace("/", "")
    for pair in ALLOWED_PAIRS:
        if compact == pair.replace("/", ""):
            return pair
    return raw


class AlpacaExecutionError(RuntimeError):
    pass


class AlpacaExecutionDisabled(AlpacaExecutionError):
    pass


def _decimal(value, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise AlpacaExecutionError(f"Invalid {field}.") from exc
    if not result.is_finite():
        raise AlpacaExecutionError(f"Invalid {field}.")
    return result


def _client_order_id(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise AlpacaExecutionError("A stable client order id is required.")
    # Alpaca accepts a bounded client_order_id. Preserve readable identifiers
    # where possible, otherwise derive a stable 48-character identifier.
    clean = re.sub(r"[^A-Za-z0-9_-]", "-", raw)
    if len(clean) > 48:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
        clean = f"{clean[:35]}-{digest}"
    return clean


class AlpacaPaperExecutionClient:
    """Paper-only crypto order adapter; no live endpoint or account mutations."""

    def __init__(self, *, timeout: float = 12.0, transport=None) -> None:
        if os.getenv("ALPACA_PAPER_ONLY", "").strip().lower() != "true":
            raise AlpacaExecutionDisabled("ALPACA_PAPER_ONLY=true is required.")
        if os.getenv("ALPACA_LIVE_ENABLED", "").strip().lower() != "false":
            raise AlpacaExecutionDisabled("ALPACA_LIVE_ENABLED=false is required.")
        if os.getenv("ALPACA_EXECUTION_ENABLED", "false").strip().lower() != "true":
            raise AlpacaExecutionDisabled("Alpaca paper execution is disabled.")
        if os.getenv("ALPACA_BASE_URL", "").strip().rstrip("/") != PAPER_URL:
            raise AlpacaExecutionDisabled("Only the Alpaca paper trading endpoint is permitted.")
        key = os.getenv("ALPACA_API_KEY", "").strip()
        secret = os.getenv("ALPACA_API_SECRET", "").strip()
        if not key or not secret:
            raise AlpacaExecutionDisabled("Alpaca API credentials are not configured.")
        self.headers = {
            "APCA-API-KEY-ID": key,
            "APCA-API-SECRET-KEY": secret,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        self.timeout = timeout
        self.transport = transport

    async def _request(self, method: str, path: str, *, params=None, payload=None):
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout, follow_redirects=False, transport=self.transport
            ) as client:
                response = await client.request(
                    method, f"{PAPER_URL}{path}", headers=self.headers,
                    params=params, json=payload,
                )
        except httpx.HTTPError as exc:
            raise AlpacaExecutionError("Alpaca paper API transport failed.") from exc
        if response.is_redirect:
            raise AlpacaExecutionError("Alpaca redirected a paper request; it was stopped.")
        if response.status_code >= 400:
            raise AlpacaExecutionError(f"Alpaca paper API returned HTTP {response.status_code}.")
        try:
            data = response.json()
        except ValueError as exc:
            raise AlpacaExecutionError("Alpaca returned a non-JSON response.") from exc
        if not isinstance(data, (dict, list)):
            raise AlpacaExecutionError("Alpaca returned an unexpected response.")
        return data

    async def get_account(self) -> dict:
        """Return the validated paper account used for sizing and reconciliation."""
        return await self._get_account()

    async def get_positions(self) -> list:
        result = await self._request("GET", "/v2/positions")
        if not isinstance(result, list):
            raise AlpacaExecutionError("Alpaca positions response was invalid.")
        return result

    async def get_position(self, symbol: str) -> dict | None:
        """Read one allowlisted crypto position when the collection endpoint omits it."""
        pair = normalize_alpaca_symbol(symbol)
        if pair not in ALLOWED_PAIRS:
            raise AlpacaExecutionError("Unsupported Alpaca position symbol.")
        encoded_symbol = quote(pair, safe="")
        try:
            result = await self._request("GET", f"/v2/positions/{encoded_symbol}")
        except AlpacaExecutionError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise
        if not isinstance(result, dict):
            raise AlpacaExecutionError("Alpaca individual position response was invalid.")
        return result

    async def get_open_orders(self) -> list:
        """Fetch only active orders for the 10-second protective monitor."""
        result = await self._request(
            "GET", "/v2/orders",
            params={"status": "open", "limit": 500, "direction": "desc"},
        )
        if not isinstance(result, list) or any(not isinstance(item, dict) for item in result):
            raise AlpacaExecutionError("Alpaca open-orders response was invalid.")
        return result

    async def get_orders(self) -> list:
        """Fetch the complete available order history, including partial/cancelled fills.

        Alpaca returns orders newest-first. Use before_order_id with the last
        order ID because the Trading API order list has no next_page_token.
        """
        orders: list[dict] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        page_size = 500
        for _ in range(20):
            params = {"status": "all", "limit": page_size, "direction": "desc"}
            if page_token:
                params["before_order_id"] = page_token
            page = await self._request("GET", "/v2/orders", params=params)
            if not isinstance(page, list) or any(not isinstance(item, dict) for item in page):
                raise AlpacaExecutionError("Alpaca orders response was invalid.")
            orders.extend(page)
            if len(page) < page_size:
                return orders
            next_token = str(page[-1].get("id") or "")
            if not next_token or next_token in seen_tokens:
                raise AlpacaExecutionError("Alpaca order history pagination repeated or omitted its cursor.")
            seen_tokens.add(next_token)
            page_token = next_token
        raise AlpacaExecutionError("Alpaca order history exceeded the pagination safety limit.")

    async def get_account_activities(self, activity_type: str) -> list:
        """Fetch full paper-account activity history for fills and fee reconciliation."""
        activity_type = str(activity_type or "").upper()
        if activity_type not in {"FILL", "CFEE", "FEE", "TRANS", "MISC"}:
            raise AlpacaExecutionError("Unsupported Alpaca account activity type.")
        activities: list[dict] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        page_size = 100
        for _ in range(50):
            params = {"page_size": page_size, "direction": "asc"}
            if page_token:
                params["page_token"] = page_token
            page = await self._request(
                "GET", f"/v2/account/activities/{activity_type}", params=params
            )
            if not isinstance(page, list) or any(not isinstance(item, dict) for item in page):
                raise AlpacaExecutionError(
                    f"Alpaca {activity_type} activity response was invalid."
                )
            activities.extend(page)
            if len(page) < page_size:
                return activities
            next_token = str(page[-1].get("id") or "")
            if not next_token or next_token in seen_tokens:
                raise AlpacaExecutionError(
                    f"Alpaca {activity_type} activity pagination repeated or omitted its cursor."
                )
            seen_tokens.add(next_token)
            page_token = next_token
        raise AlpacaExecutionError(
            f"Alpaca {activity_type} activity history exceeded the pagination safety limit."
        )

    async def get_portfolio_history(self) -> dict:
        """Fetch Alpaca's account-level equity/P&L history for reconciliation."""
        result = await self._request(
            "GET",
            "/v2/account/portfolio/history",
            params={
                # A one-day, one-minute continuous series keeps the last equity
                # point close to the read-only account snapshot. Daily "all"
                # history can lag by multiple days and must not be compared to
                # current cash/equity as if it were a live mark.
                "period": "1D",
                "timeframe": "1Min",
                "intraday_reporting": "continuous",
                "pnl_reset": "no_reset",
            },
        )
        if not isinstance(result, dict):
            raise AlpacaExecutionError("Alpaca portfolio history response was invalid.")
        return result

    async def _get_account(self) -> dict:
        account = await self._request("GET", "/v2/account")
        if not isinstance(account, dict):
            raise AlpacaExecutionError("Alpaca account response was invalid.")
        if account.get("status") != "ACTIVE":
            raise AlpacaExecutionError("Alpaca paper account is not ACTIVE.")
        if any(account.get(flag) is True for flag in (
            "trading_blocked", "account_blocked", "trade_suspended_by_user"
        )):
            raise AlpacaExecutionError("Alpaca account trading is blocked.")
        if account.get("crypto_status") != "ACTIVE":
            raise AlpacaExecutionError("Alpaca crypto trading is not ACTIVE.")
        return account

    async def _get_asset(self, pair: str) -> dict:
        encoded = quote(pair, safe="")
        asset = await self._request("GET", f"/v2/assets/{encoded}")
        if not isinstance(asset, dict):
            raise AlpacaExecutionError("Alpaca asset response was invalid.")
        if asset.get("symbol") != pair or asset.get("class") != "crypto":
            raise AlpacaExecutionError("Instrument is not an Alpaca USD crypto asset.")
        if asset.get("status") != "active" or asset.get("tradable") is not True:
            raise AlpacaExecutionError("Instrument is not currently tradable on Alpaca.")
        return asset

    async def get_order_by_client_id(self, client_order_id: str):
        return await self._request(
            "GET", f"/v2/orders:by_client_order_id",
            params={"client_order_id": client_order_id},
        )

    async def submit_market_order(
        self, *, pair: str, side: str, quantity, client_order_id: str
    ) -> dict:
        normalized = str(pair).strip().upper()
        if normalized not in ALLOWED_PAIRS:
            raise AlpacaExecutionError("Pair is not in the initial Alpaca crypto execution allowlist.")
        side = str(side).strip().lower()
        if side not in {"buy", "sell"}:
            raise AlpacaExecutionError("Only BUY or SELL orders are supported.")
        qty = _decimal(quantity, "quantity")
        if qty <= 0:
            raise AlpacaExecutionError("Order quantity must be positive.")
        client_id = _client_order_id(client_order_id)

        # Reconcile first. This also makes repeated calls idempotent.
        try:
            existing = await self.get_order_by_client_id(client_id)
            if isinstance(existing, dict) and existing.get("id"):
                return existing
        except AlpacaExecutionError as exc:
            # A 404 is the expected "not found" response. Do not treat auth,
            # rate-limit, or server failures as permission to submit.
            if "HTTP 404" not in str(exc):
                raise

        await self._get_account()
        asset = await self._get_asset(normalized)
        increment = _decimal(asset.get("min_trade_increment", "0.00000001"), "asset increment")
        minimum = _decimal(asset.get("min_order_size", "0"), "asset minimum order size")
        if increment <= 0 or minimum < 0:
            raise AlpacaExecutionError("Alpaca returned invalid crypto quantity constraints.")
        rounded = (qty / increment).to_integral_value(rounding=ROUND_DOWN) * increment
        if rounded < minimum or rounded <= 0:
            raise AlpacaExecutionError("Risk-approved quantity is below the Alpaca minimum order size.")

        order = {
            "symbol": normalized,
            "qty": format(rounded, "f"),
            "side": side,
            "type": "market",
            "time_in_force": "ioc",
            "client_order_id": client_id,
        }
        try:
            result = await self._request("POST", "/v2/orders", payload=order)
        except AlpacaExecutionError:
            # A timeout/transport failure can happen after Alpaca accepted the
            # order. Reconcile by id before surfacing ambiguity; never blindly retry.
            try:
                existing = await self.get_order_by_client_id(client_id)
                if isinstance(existing, dict) and existing.get("id"):
                    return existing
            except AlpacaExecutionError:
                pass
            raise AlpacaExecutionError(
                "Order submission outcome is unknown; reconcile by client_order_id before retrying."
            )
        if not isinstance(result, dict) or not result.get("id"):
            raise AlpacaExecutionError("Alpaca did not return a confirmed order identifier.")
        return result
