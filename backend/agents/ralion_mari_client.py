"""Server-side Ralion OS Mari Intelligence client.

Mari output is untrusted research text. Callers may display it as context only;
it must never be parsed into or applied to a trade action or risk parameter.
"""
import asyncio
import os

import httpx


DEFAULT_INTELLIGENCE_URL = "https://rasalilabs.com/ralion/api/mari/v1/intelligence"


class RalionMariNotConfigured(RuntimeError):
    pass


class RalionMariHTTPError(RuntimeError):
    def __init__(self, status_code: int, retry_after_seconds: float | None = None):
        self.status_code = int(status_code)
        self.retry_after_seconds = retry_after_seconds
        super().__init__(f"Ralion Mari returned HTTP {self.status_code}.")


class RalionMariClient:
    def __init__(self):
        self.url = os.getenv("RALION_MARI_BASE_URL", DEFAULT_INTELLIGENCE_URL).strip()
        self.api_key = os.getenv("RALION_MARI_API_KEY", "").strip()
        try:
            configured_timeout = float(os.getenv("RALION_MARI_TIMEOUT_SECONDS", "15"))
        except (TypeError, ValueError):
            configured_timeout = 15.0
        self.timeout = min(25.0, max(5.0, configured_timeout))
        try:
            configured_interval = float(os.getenv("RALION_MARI_MIN_REQUEST_INTERVAL_SECONDS", "30"))
        except (TypeError, ValueError):
            configured_interval = 30.0
        self.min_request_interval_seconds = min(120.0, max(0.0, configured_interval))
        self._request_lock = asyncio.Lock()
        self._last_request_at = 0.0
        self._cooldown_until = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.url and self.api_key)

    async def analyse(self, *, pair: str, ticker: dict, market: dict,
                      technical: dict, risk: dict, deterministic_proposal: dict,
                      performance: dict) -> str:
        if not self.configured:
            raise RalionMariNotConfigured(
                "Set RALION_MARI_BASE_URL and RALION_MARI_API_KEY on the server."
            )

        prompt = (
            "Provide an independent, evidence-bound market research note for this paper-trading "
            "system. You are advisory only. Do not issue BUY, SELL, HOLD, entry, exit, sizing, "
            "leverage, stop-loss, take-profit, or order instructions. Do not alter or second-guess "
            "the deterministic proposal. Identify relevant context, risks, uncertainty, and data "
            "limitations. Use only supplied data; do not invent live prices or events. "
            "Return concise JSON with keys: observations (array of strings), risks (array of strings), "
            "uncertainties (array of strings), summary (string).\n\n"
            f"Pair: {pair}\nTicker: {ticker}\nMarket findings: {market}\n"
            f"Technical findings: {technical}\nRisk findings: {risk}\n"
            f"Deterministic proposal (read-only context): {deterministic_proposal}\n"
            f"Performance context: {performance}"
        )
        payload = {"query": prompt, "responseFormat": "json"}
        async with self._request_lock:
            loop = asyncio.get_running_loop()
            now = loop.time()
            next_allowed = max(
                self._cooldown_until,
                self._last_request_at + self.min_request_interval_seconds,
            )
            wait_seconds = max(0.0, next_allowed - now)
            if wait_seconds:
                await asyncio.sleep(wait_seconds)

            self._last_request_at = loop.time()
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(
                    self.url,
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    retry_after = None
                    if response.status_code == 429:
                        try:
                            retry_after = max(1.0, float(response.headers.get("Retry-After", "60")))
                        except (TypeError, ValueError):
                            retry_after = 60.0
                        self._cooldown_until = max(
                            self._cooldown_until, loop.time() + retry_after
                        )
                    # Preserve only status and retry delay; never log response bodies or credentials.
                    raise RalionMariHTTPError(
                        response.status_code, retry_after_seconds=retry_after
                    ) from exc
                data = response.json()

        if not isinstance(data, dict) or data.get("success") is not True:
            raise RuntimeError("Ralion Mari returned an unsuccessful response.")
        answer = data.get("answer")
        if not isinstance(answer, str) or not answer.strip():
            structured = data.get("data")
            if isinstance(structured, dict):
                import json
                answer = json.dumps(structured, ensure_ascii=True)
        if not isinstance(answer, str) or not answer.strip():
            raise RuntimeError("Ralion Mari returned an empty advisory.")
        return answer.strip()[:1600]


ralion_mari_client = RalionMariClient()
