"""Read-only Alpaca paper-account diagnostics.

This module intentionally exposes GET-only operations. It never imports an
order client and contains no order submission, cancellation, replacement,
funding, or account-configuration mutation code.
"""
from __future__ import annotations

import hmac
import logging
import os
from collections import Counter
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Header, HTTPException

router = APIRouter()
logger = logging.getLogger(__name__)

PAPER_TRADING_URL = "https://paper-api.alpaca.markets"
MARKET_DATA_URL = "https://data.alpaca.markets"


class AlpacaConfigurationError(RuntimeError):
    pass


class AlpacaDiagnosticsError(RuntimeError):
    pass


def _required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise AlpacaConfigurationError(f"Missing required environment variable: {name}")
    return value


def _validate_origin(value: str, expected: str, label: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or value.rstrip("/") != expected
    ):
        raise AlpacaConfigurationError(
            f"{label} must be exactly {expected}; non-paper trading endpoints are refused."
        )
    return expected


class AlpacaReadOnlyClient:
    """Small HTTP client whose only request method is GET."""

    def __init__(self) -> None:
        if os.getenv("ALPACA_PAPER_ONLY", "").strip().lower() != "true":
            raise AlpacaConfigurationError("ALPACA_PAPER_ONLY=true is required.")
        if os.getenv("ALPACA_LIVE_ENABLED", "").strip().lower() != "false":
            raise AlpacaConfigurationError("ALPACA_LIVE_ENABLED=false is required.")
        self.trading_url = _validate_origin(
            _required_env("ALPACA_BASE_URL"), PAPER_TRADING_URL, "ALPACA_BASE_URL"
        )
        self.data_url = _validate_origin(
            os.getenv("ALPACA_DATA_URL", MARKET_DATA_URL).strip(),
            MARKET_DATA_URL,
            "ALPACA_DATA_URL",
        )
        self.key = _required_env("ALPACA_API_KEY")
        self.secret = _required_env("ALPACA_API_SECRET")
        self.headers = {
            "APCA-API-KEY-ID": self.key,
            "APCA-API-SECRET-KEY": self.secret,
            "Accept": "application/json",
        }

    async def _get(self, base_url: str, path: str, params: dict | None = None):
        # All outbound requests are GET, redirects are disabled so credentials
        # cannot be forwarded to an unexpected host, and response bodies are
        # never included in raised errors or logs.
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=False) as client:
            response = await client.get(
                f"{base_url}{path}", headers=self.headers, params=params
            )
        if response.is_redirect:
            raise AlpacaDiagnosticsError("Alpaca returned a redirect; request was stopped.")
        if response.status_code >= 400:
            raise AlpacaDiagnosticsError(f"Alpaca returned HTTP {response.status_code}.")
        try:
            payload = response.json()
        except ValueError as exc:
            raise AlpacaDiagnosticsError("Alpaca returned a non-JSON response.") from exc
        if not isinstance(payload, (dict, list)):
            raise AlpacaDiagnosticsError("Alpaca returned an unexpected response format.")
        return payload

    async def get_account(self):
        return await self._get(self.trading_url, "/v2/account")

    async def get_assets(self, asset_class: str):
        return await self._get(
            self.trading_url,
            "/v2/assets",
            {"status": "active", "asset_class": asset_class},
        )

    async def get_positions(self):
        return await self._get(self.trading_url, "/v2/positions")

    async def get_orders(self):
        return await self._get(
            self.trading_url,
            "/v2/orders",
            {"status": "all", "limit": 100, "direction": "desc"},
        )

    async def get_stock_data_probe(self):
        return await self._get(self.data_url, "/v2/stocks/SPY/quotes/latest")

    async def get_crypto_data_probe(self):
        return await self._get(
            self.data_url,
            "/v1beta3/crypto/us/latest/quotes",
            {"symbols": "BTC/USD"},
        )


def _configuration_status() -> dict:
    names = (
        "ALPACA_API_KEY",
        "ALPACA_API_SECRET",
        "ALPACA_BASE_URL",
        "ALPACA_DATA_URL",
        "ALPACA_PAPER_ONLY",
        "ALPACA_LIVE_ENABLED",
        "ALPACA_EXECUTION_ENABLED",
    )
    present = {name: bool(os.getenv(name, "").strip()) for name in names}
    paper_flag = os.getenv("ALPACA_PAPER_ONLY", "").strip().lower() == "true"
    live_flag = os.getenv("ALPACA_LIVE_ENABLED", "").strip().lower() == "false"
    trading_url = os.getenv("ALPACA_BASE_URL", "").strip().rstrip("/")
    data_url = os.getenv("ALPACA_DATA_URL", MARKET_DATA_URL).strip().rstrip("/")
    return {
        "provider": "alpaca",
        "configured": all(present[name] for name in names if name != "ALPACA_EXECUTION_ENABLED"),
        "variables_present": present,
        "paper_only": paper_flag,
        "live_execution_disabled": live_flag,
        "paper_endpoint_configured": trading_url == PAPER_TRADING_URL,
        "market_data_endpoint_configured": data_url == MARKET_DATA_URL,
        "read_only_diagnostics": True,
        "execution_enabled": False,
        "execution_flag_enabled": os.getenv("ALPACA_EXECUTION_ENABLED", "false").strip().lower() == "true",
        "execution_adapter_integrated": False,
        "live_orders_enabled": False,
    }


@router.get("/status")
async def alpaca_status():
    """Report safe configuration metadata without making an Alpaca request."""
    return _configuration_status()


@router.get("/connection-test")
async def alpaca_connection_test():
    """Verify Alpaca paper credentials and read-only account/data access."""
    config = _configuration_status()
    if not config["configured"]:
        raise HTTPException(status_code=503, detail={
            "message": "Alpaca configuration is incomplete.",
            "configuration": config,
        })
    if not config["paper_only"] or not config["live_execution_disabled"]:
        raise HTTPException(status_code=503, detail={
            "message": "Paper-only safeguards are not correctly configured.",
            "configuration": config,
        })

    try:
        client = AlpacaReadOnlyClient()
    except AlpacaConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    checks: dict = {
        "account": {"status": "not_checked"},
        "equities_assets": {"status": "not_checked"},
        "crypto_assets": {"status": "not_checked"},
        "positions": {"status": "not_checked"},
        "orders_history": {"status": "not_checked"},
        "stock_market_data": {"status": "not_checked"},
        "crypto_market_data": {"status": "not_checked"},
    }

    try:
        account = await client.get_account()
        checks["account"] = {
            "status": "passed",
            "account_status": account.get("status"),
            "currency": account.get("currency"),
            "trading_blocked": account.get("trading_blocked"),
            "account_blocked": account.get("account_blocked"),
            "trade_suspended_by_user": account.get("trade_suspended_by_user"),
            "crypto_status": account.get("crypto_status"),
            "paper_endpoint_authenticated": True,
        }

        for asset_class, key in (("us_equity", "equities_assets"), ("crypto", "crypto_assets")):
            try:
                assets = await client.get_assets(asset_class)
                if not isinstance(assets, list):
                    raise AlpacaDiagnosticsError("Alpaca asset response was not a list.")
                checks[key] = {
                    "status": "passed",
                    "active_asset_count": len(assets),
                    "asset_class": asset_class,
                }
            except AlpacaDiagnosticsError as exc:
                checks[key] = {"status": "failed", "error": str(exc)}

        try:
            positions = await client.get_positions()
            checks["positions"] = {
                "status": "passed",
                "open_position_count": len(positions) if isinstance(positions, list) else None,
            }
            if not isinstance(positions, list):
                checks["positions"] = {"status": "failed", "error": "Unexpected positions response."}
        except AlpacaDiagnosticsError as exc:
            checks["positions"] = {"status": "failed", "error": str(exc)}

        try:
            orders = await client.get_orders()
            if not isinstance(orders, list):
                raise AlpacaDiagnosticsError("Alpaca order-history response was not a list.")
            status_counts = Counter(str(item.get("status", "unknown")) for item in orders if isinstance(item, dict))
            checks["orders_history"] = {
                "status": "passed",
                "orders_returned": len(orders),
                "status_counts": dict(status_counts),
                "limit": 100,
                "note": "Most recent 100 orders; this is a read-only sample, not a full history export.",
            }
        except AlpacaDiagnosticsError as exc:
            checks["orders_history"] = {"status": "failed", "error": str(exc)}

        for method_name, key in (
            ("get_stock_data_probe", "stock_market_data"),
            ("get_crypto_data_probe", "crypto_market_data"),
        ):
            try:
                await getattr(client, method_name)()
                checks[key] = {"status": "passed", "probe": "latest quote endpoint reachable"}
            except AlpacaDiagnosticsError as exc:
                checks[key] = {"status": "failed", "error": str(exc)}

    except AlpacaDiagnosticsError as exc:
        # Account auth is the prerequisite for interpreting the remaining
        # checks. Avoid leaking upstream response bodies or credential values.
        logger.warning("alpaca_read_only_diagnostics_failed error=%s", type(exc).__name__)
        raise HTTPException(status_code=502, detail={
            "message": "Alpaca paper-account authentication or account read failed.",
            "error": str(exc),
            "checks": checks,
            "read_only": True,
            "execution_enabled": False,
        }) from exc
    except httpx.HTTPError as exc:
        logger.warning("alpaca_read_only_diagnostics_transport_failed error=%s", type(exc).__name__)
        raise HTTPException(status_code=502, detail={
            "message": "Alpaca diagnostics could not reach the API.",
            "error": type(exc).__name__,
            "checks": checks,
            "read_only": True,
            "execution_enabled": False,
        }) from exc

    passed = sum(1 for value in checks.values() if value.get("status") == "passed")
    failed = sum(1 for value in checks.values() if value.get("status") == "failed")
    return {
        "provider": "alpaca",
        "environment": "paper",
        "authenticated": checks["account"]["status"] == "passed",
        "read_only": True,
        "execution_enabled": False,
        "live_orders_enabled": False,
        "summary": {"checks_passed": passed, "checks_failed": failed, "checks_total": len(checks)},
        "checks": checks,
    }


def _require_portfolio_access(token: str | None) -> None:
    expected = (
        os.getenv("ALPACA_PORTFOLIO_ACCESS_TOKEN", "").strip()
        or os.getenv("PAPER_API_TOKEN", "").strip()
    )
    if not expected or not token or not hmac.compare_digest(expected, token):
        raise HTTPException(status_code=401, detail="Valid portfolio access token required.")


@router.get("/portfolio")
async def alpaca_paper_portfolio(x_paper_token: str | None = Header(default=None, alias="X-Paper-Token")):
    """Return the latest isolated Alpaca paper portfolio snapshot, if synchronized."""
    _require_portfolio_access(x_paper_token)
    from database import get_database

    db = await get_database()
    snapshot = await db.alpaca_paper_portfolio.find_one({"_id": "current"})
    if not snapshot:
        return {
            "provider": "alpaca",
            "environment": "paper",
            "synchronized": False,
            "message": "No Alpaca portfolio snapshot exists yet. Call POST /portfolio/sync.",
        }
    snapshot.pop("_id", None)
    return {"synchronized": True, **snapshot}


@router.post("/portfolio/sync")
async def sync_alpaca_paper_portfolio(x_paper_token: str | None = Header(default=None, alias="X-Paper-Token")):
    """Read account, positions and recent orders; persist only isolated snapshots."""
    _require_portfolio_access(x_paper_token)
    from database import get_database
    from paper_trading.alpaca_portfolio import sync_alpaca_paper_portfolio as sync_snapshot

    config = _configuration_status()
    if not config["configured"] or not config["paper_only"] or not config["live_execution_disabled"]:
        raise HTTPException(status_code=503, detail="Alpaca paper-only configuration is not ready.")

    try:
        client = AlpacaReadOnlyClient()
        db = await get_database()
        snapshot = await sync_snapshot(db, client)
    except (AlpacaConfigurationError, AlpacaDiagnosticsError, ValueError) as exc:
        logger.warning("alpaca_portfolio_sync_rejected error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("alpaca_portfolio_sync_failed error_type=%s", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="Alpaca portfolio synchronization failed. No broker order was submitted.",
        ) from exc

    snapshot.pop("_id", None)
    return {"synchronized": True, **snapshot}
