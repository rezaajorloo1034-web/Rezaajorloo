"""Read-only Binance Spot market-data adapter (public endpoints only)."""
from __future__ import annotations

import time
from typing import Any

import httpx

BASE_URL = "https://data-api.binance.vision"
class ExchangeDataError(RuntimeError):
    pass


async def _get(path: str, params: dict[str, Any] | None = None) -> Any:
    timeout = httpx.Timeout(10.0, connect=4.0)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.get(f"{BASE_URL}{path}", params=params)
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ExchangeDataError(f"Binance public market-data request failed: {type(exc).__name__}") from exc


def eligible_usdt_spot_symbols(exchange_info: dict[str, Any], tickers: list[dict[str, Any]], limit: int) -> list[str]:
    """Select active USDT spot pairs by quote volume; exclude leveraged-token suffixes."""
    if not isinstance(exchange_info, dict) or not isinstance(exchange_info.get("symbols"), list):
        raise ExchangeDataError("Binance exchange-info response has an invalid schema.")
    active = {
        str(item.get("symbol", "")).upper()
        for item in exchange_info["symbols"]
        if isinstance(item, dict)
        and item.get("status") == "TRADING"
        and item.get("isSpotTradingAllowed", True) is not False
        and item.get("quoteAsset") == "USDT"
        and item.get("baseAsset")
        and not str(item.get("baseAsset", "")).upper().endswith(("UP", "DOWN", "BULL", "BEAR"))
    }
    ranked: list[tuple[float, str]] = []
    for item in tickers:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol", "")).upper()
        if symbol not in active:
            continue
        try:
            volume = float(item.get("quoteVolume", 0))
            last_price = float(item.get("lastPrice", 0))
        except (TypeError, ValueError, OverflowError):
            continue
        if volume > 0 and last_price > 0:
            ranked.append((volume, symbol))
    ranked.sort(reverse=True)
    selected = [symbol for _, symbol in ranked[:max(1, min(int(limit), 40))]]
    # Include the gold-backed PAXG/USDT market as a clearly labelled proxy
    # even when its 24h turnover is outside the general top-N universe.
    if any(symbol == "PAXGUSDT" for _, symbol in ranked) and "PAXGUSDT" not in selected:
        selected.append("PAXGUSDT")
    return selected


def parse_orderbook(symbol: str, payload: dict[str, Any]) -> dict[str, Any]:
    def levels(key: str) -> list[dict[str, float]]:
        raw = payload.get(key)
        if not isinstance(raw, list):
            return []
        output = []
        for item in raw:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            try:
                price, amount = float(item[0]), float(item[1])
            except (TypeError, ValueError, OverflowError):
                continue
            if price > 0 and amount > 0:
                output.append({"price": price, "amount": amount})
        return output
    bids, asks = levels("bids"), levels("asks")
    if not bids or not asks:    bids.sort(key=lambda level: level["price"], reverse=True)
    asks.sort(key=lambda level: level["price"])
    bids, asks = bids[:20], asks[:20]

        raise ExchangeDataError(f"Binance order book for {symbol} is empty or malformed.")
    return {
        "exchange": "binance",
        "symbol": symbol,
        "bids": bids,
        "asks": asks,
        "updated_at": payload.get("lastUpdateId"),
        "source": f"{BASE_URL}/api/v3/depth",
        "quote_currency": "USDT",
    }


def parse_closed_klines(payload: list[Any], interval_seconds: int, now_ms: int | None = None) -> list[dict[str, Any]]:
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    candles = []
    if not isinstance(payload, list):
        raise ExchangeDataError("Binance kline response has an invalid schema.")
    for row in payload:
        if not isinstance(row, list) or len(row) < 7:
            continue
        try:
            open_ms = int(row[0])
            close_ms = int(row[6])
            if close_ms >= now_ms:
                continue
            candles.append({
                "time": open_ms // 1000,
                "open": float(row[1]),
                "high": float(row[2]),
                "low": float(row[3]),
                "close": float(row[4]),
                "volume": float(row[5]),
            })
        except (TypeError, ValueError, OverflowError):
            continue
    candles.sort(key=lambda item: item["time"])
    # Reject gaps and malformed OHLC rather than quietly analyzing partial history.
    for candle in candles:
        if not all(candle[k] > 0 for k in ("open", "high", "low", "close")) or candle["volume"] <= 0:
            raise ExchangeDataError("Binance kline contains non-positive OHLCV values.")
        if candle["high"] < max(candle["open"], candle["close"], candle["low"]):
            raise ExchangeDataError("Binance kline contains inconsistent OHLC values.")
        if candle["low"] > min(candle["open"], candle["close"], candle["high"]):
            raise ExchangeDataError("Binance kline contains inconsistent OHLC values.")
    if any(b["time"] - a["time"] != interval_seconds for a, b in zip(candles, candles[1:])):
        raise ExchangeDataError("Binance closed kline history contains a time gap.")
    return candles


async def get_spot_universe(limit: int = 40) -> list[str]:
    info, tickers = await __import__("asyncio").gather(
        _get("/api/v3/exchangeInfo"),
        _get("/api/v3/ticker/24hr"),
    )
    if not isinstance(tickers, list):
        raise ExchangeDataError("Binance 24h ticker response has an invalid schema.")
    return eligible_usdt_spot_symbols(info, tickers, limit)


async def get_orderbook(symbol: str, limit: int = 20) -> dict[str, Any]:
    clean = symbol.strip().upper()
    if not clean.isalnum() or not clean.endswith("USDT"):
        raise ValueError("Only alphanumeric USDT spot symbols are supported.")
    payload = await _get("/api/v3/depth", {"symbol": clean, "limit": min(max(limit, 5), 100)})
    if not isinstance(payload, dict):
        raise ExchangeDataError("Binance depth response has an invalid schema.")
    return parse_orderbook(clean, payload)


async def get_klines(symbol: str, interval: str, limit: int = 100) -> list[dict[str, Any]]:
    intervals = {"5m": 300, "15m": 900}
    if interval not in intervals:
        raise ValueError("Only 5m and 15m intervals are supported.")
    clean = symbol.strip().upper()
    if not clean.isalnum() or not clean.endswith("USDT"):
        raise ValueError("Only alphanumeric USDT spot symbols are supported.")
    payload = await _get("/api/v3/klines", {
        "symbol": clean, "interval": interval, "limit": min(max(limit, 55), 500)
    })
    return parse_closed_klines(payload, intervals[interval])
