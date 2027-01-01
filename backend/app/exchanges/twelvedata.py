"""Twelve Data REST adapter for public FX quotes and OHLCV-like price bars.

Forex bars often do not expose centralized traded volume; this adapter keeps
volume absent rather than inventing a volume series.
"""
from __future__ import annotations

import asyncio
import math
import os
import time
from datetime import datetime, timezone
from typing import Any

import httpx

BASE_URL = "https://api.twelvedata.com"
_REQUEST_LOCK = asyncio.Lock()
_LAST_REQUEST_MONOTONIC = 0.0
MIN_REQUEST_SPACING_SECONDS = 8.5
DEFAULT_FX_SYMBOLS = ("EUR/USD", "GBP/USD", "USD/JPY", "XAU/USD", "XAG/USD")


class TwelveDataError(RuntimeError):
    pass


def configured_api_key() -> str:
    return os.getenv("TWELVEDATA_API_KEY", "").strip()


def is_configured() -> bool:
    return bool(configured_api_key())


def _parse_utc_timestamp(value: Any) -> int:
    """Parse Twelve Data's Unix timestamp or UTC datetime representation."""
    if isinstance(value, (int, float)) or (
        isinstance(value, str) and value.strip().replace(".", "", 1).isdigit()
    ):
        numeric = float(value)
        if not math.isfinite(numeric) or numeric <= 0:
            raise ValueError("Timestamp must be finite and positive.")
        if numeric >= 1_000_000_000_000:
            numeric /= 1000.0
        return int(numeric)

    if not isinstance(value, str) or not value.strip():
        raise ValueError("Timestamp is empty.")
    normalized = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        parsed = datetime.strptime(value.strip(), "%Y-%m-%d %H:%M:%S")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.astimezone(timezone.utc).timestamp())


async def _get(path: str, params: dict[str, Any]) -> dict[str, Any]:
    global _LAST_REQUEST_MONOTONIC
    key = configured_api_key()
    if not key:
        raise TwelveDataError("TWELVEDATA_API_KEY is not configured.")
    try:
        async with _REQUEST_LOCK:
            wait_seconds = MIN_REQUEST_SPACING_SECONDS - (time.monotonic() - _LAST_REQUEST_MONOTONIC)
            if wait_seconds > 0:
                await asyncio.sleep(wait_seconds)
            _LAST_REQUEST_MONOTONIC = time.monotonic()
            async with httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=5.0)) as client:
                response = await client.get(
                    f"{BASE_URL}{path}",
                    params=params,
                    headers={"Authorization": f"apikey {key}"},
                )
                response.raise_for_status()
                payload = response.json()
    except httpx.HTTPStatusError as exc:
        # Keep provider diagnostics useful (e.g. 403/429) without logging headers or credentials.
        raise TwelveDataError(
            f"Twelve Data request failed: HTTP {exc.response.status_code}"
        ) from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise TwelveDataError(f"Twelve Data request failed: {type(exc).__name__}") from exc
    if not isinstance(payload, dict):
        raise TwelveDataError("Twelve Data returned an unexpected response schema.")
    if payload.get("status") == "error" or payload.get("code"):
        message = str(payload.get("message") or "provider error")
        raise TwelveDataError(f"Twelve Data rejected the request: {message[:180]}")
    return payload


async def get_fx_candles(symbol: str, interval: str, outputsize: int = 100) -> list[dict[str, Any]]:
    if symbol not in DEFAULT_FX_SYMBOLS:
        raise ValueError("FX symbol is not in the configured allowlist.")
    if interval not in ("5min", "15min"):
        raise ValueError("Only 5min and 15min FX intervals are supported.")
    payload = await _get("/time_series", {
        "symbol": symbol,
        "interval": interval,
        "outputsize": min(max(int(outputsize), 55), 100),
        "order": "ASC",
        "timezone": "UTC",
        "format": "JSON",
    })
    values = payload.get("values")
    if not isinstance(values, list):
        raise TwelveDataError("Twelve Data time-series response has no values array.")
    candles = []
    for row in values:
        if not isinstance(row, dict):
            continue
        try:
            candles.append({
                "time": _parse_utc_timestamp(row["datetime"]),
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
            })
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    candles.sort(key=lambda item: item["time"])
    interval_seconds = 300 if interval == "5min" else 900
    if len(candles) < 55:
        raise TwelveDataError(f"Twelve Data returned only {len(candles)} valid {interval} candles for {symbol}.")
    for candle in candles:
        if not all(candle[key] > 0 for key in ("open", "high", "low", "close")):
            raise TwelveDataError("Twelve Data returned non-positive FX prices.")
        if candle["high"] < max(candle["open"], candle["close"], candle["low"]):
            raise TwelveDataError("Twelve Data returned inconsistent OHLC data.")
        if candle["low"] > min(candle["open"], candle["close"], candle["high"]):
            raise TwelveDataError("Twelve Data returned inconsistent OHLC data.")
    if any(b["time"] - a["time"] != interval_seconds for a, b in zip(candles, candles[1:])):
        raise TwelveDataError("Twelve Data FX history contains missing candle intervals.")
    return candles


async def get_fx_quote(symbol: str) -> dict[str, Any]:
    if symbol not in DEFAULT_FX_SYMBOLS:
        raise ValueError("FX symbol is not in the configured allowlist.")
    payload = await _get("/quote", {"symbol": symbol, "format": "JSON", "timezone": "UTC"})
    try:
        price = float(payload["close"])
        bid = float(payload.get("bid") or 0)
        ask = float(payload.get("ask") or 0)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise TwelveDataError("Twelve Data quote does not contain a valid price.") from exc
    spread_percent = ((ask - bid) / ((ask + bid) / 2) * 100) if bid > 0 and ask > bid else None
    # Twelve Data documents a Unix "timestamp" on quote responses; retain
    # datetime as a compatibility fallback for older response shapes.
    quote_timestamp = payload.get("timestamp") or payload.get("datetime") or payload.get("last_update_at")
    try:
        quote_timestamp_unix = _parse_utc_timestamp(quote_timestamp)
    except (TypeError, ValueError, OverflowError):
        quote_timestamp_unix = None
    return {
        "symbol": symbol,
        "last_price": price,
        "bid": bid if bid > 0 else None,
        "ask": ask if ask > 0 else None,
        "spread_percent": spread_percent,
        "quote_timestamp": quote_timestamp,
        "quote_timestamp_unix": quote_timestamp_unix,
        "source": "twelve_data",
    }
