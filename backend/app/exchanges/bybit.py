"""Public Bybit V5 linear USDT perpetual market data; no private credentials."""
from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

BASE_URL = "https://api.bybit.com"


class BybitMarketDataError(RuntimeError):
    pass


async def _get(path: str, params: dict[str, Any]) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=4.0)) as client:
            response = await client.get(f"{BASE_URL}{path}", params=params)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise BybitMarketDataError(f"Bybit public market data failed: {type(exc).__name__}") from exc
    if not isinstance(payload, dict) or payload.get("retCode") != 0:
        code = payload.get("retCode") if isinstance(payload, dict) else "invalid"
        raise BybitMarketDataError(f"Bybit returned retCode={code}")
    result = payload.get("result")
    if not isinstance(result, dict):
        raise BybitMarketDataError("Bybit response has no result object.")
    return result


def eligible_linear_perpetuals(instruments: dict[str, Any], tickers: dict[str, Any], limit: int = 20) -> list[str]:
    rows = instruments.get("list")
    ticker_rows = tickers.get("list")
    if not isinstance(rows, list) or not isinstance(ticker_rows, list):
        raise BybitMarketDataError("Bybit instruments/tickers response has invalid list fields.")
    active = {
        str(item.get("symbol", "")).upper()
        for item in rows
        if isinstance(item, dict)
        and item.get("status") == "Trading"
        and item.get("contractType") == "LinearPerpetual"
        and item.get("quoteCoin") == "USDT"
        and item.get("settleCoin") == "USDT"
    }
    ranked = []
    for item in ticker_rows:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol", "")).upper()
        if symbol not in active:
            continue
        try:
            turnover = float(item.get("turnover24h") or 0)
            last_price = float(item.get("lastPrice") or 0)
            mark_price = float(item.get("markPrice") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if turnover > 0 and last_price > 0 and mark_price > 0:
            ranked.append((turnover, symbol))
    ranked.sort(reverse=True)
    selected = [symbol for _, symbol in ranked[:max(1, min(int(limit), 40))]]
    available = {symbol for _, symbol in ranked}
    for symbol in ("XAUTUSDT", "PAXGUSDT"):
        if symbol in available and symbol not in selected:
            selected.append(symbol)
    return selected


def parse_orderbook(symbol: str, result: dict[str, Any]) -> dict[str, Any]:
    raw = result.get("b"), result.get("a")
    def levels(rows: Any) -> list[dict[str, float]]:
        if not isinstance(rows, list):
            return []
        output = []
        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                continue
            try:
                price, size = float(row[0]), float(row[1])
            except (TypeError, ValueError, OverflowError):
                continue
            if price > 0 and size > 0:
                output.append({"price": price, "amount": size})
        return output
    bids, asks = levels(raw[0]), levels(raw[1])
    if not bids or not asks:    bids.sort(key=lambda level: level["price"], reverse=True)
    asks.sort(key=lambda level: level["price"])
    bids, asks = bids[:20], asks[:20]

        raise BybitMarketDataError(f"Bybit orderbook for {symbol} is empty or malformed.")
    return {
        "exchange": "bybit",
        "market_type": "linear_usdt_perpetual",
        "symbol": symbol,
        "bids": bids,
        "asks": asks,
        "quote_currency": "USDT",
        "short_selling_supported": True,
    }


def parse_closed_klines(result: dict[str, Any], interval_seconds: int, now_ms: int | None = None) -> list[dict[str, Any]]:
    rows = result.get("list")
    if not isinstance(rows, list):
        raise BybitMarketDataError("Bybit kline response has no list.")
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    candles = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            start_ms = int(row[0])
            if start_ms + interval_seconds * 1000 > now_ms:
                continue
            candles.append({
                "time": start_ms // 1000,
                "open": float(row[1]),
                "high": float(row[2]),
                "low": float(row[3]),
                "close": float(row[4]),
                "volume": float(row[5]),
            })
        except (TypeError, ValueError, OverflowError):
            continue
    candles.sort(key=lambda item: item["time"])
    for candle in candles:
        if not all(candle[key] > 0 for key in ("open", "high", "low", "close")) or candle["volume"] <= 0:
            raise BybitMarketDataError("Bybit candles contain invalid OHLCV values.")
        if candle["high"] < max(candle["open"], candle["close"], candle["low"]):
            raise BybitMarketDataError("Bybit candle has inconsistent OHLC values.")
        if candle["low"] > min(candle["open"], candle["close"], candle["high"]):
            raise BybitMarketDataError("Bybit candle has inconsistent OHLC values.")
    if any(b["time"] - a["time"] != interval_seconds for a, b in zip(candles, candles[1:])):
        raise BybitMarketDataError("Bybit candle history contains missing intervals.")
    return candles


async def get_universe(limit: int = 20) -> list[str]:
    instruments, tickers = await asyncio.gather(
        _get("/v5/market/instruments-info", {"category": "linear", "limit": 1000}),
        _get("/v5/market/tickers", {"category": "linear"}),
    )
    return eligible_linear_perpetuals(instruments, tickers, limit)


async def get_orderbook(symbol: str, limit: int = 50) -> dict[str, Any]:
    clean = symbol.strip().upper()
    if not clean.isalnum() or not clean.endswith("USDT"):
        raise ValueError("Only Bybit USDT linear perpetual symbols are supported.")
    result = await _get("/v5/market/orderbook", {
        "category": "linear", "symbol": clean, "limit": min(max(int(limit), 5), 200)
    })
    return parse_orderbook(clean, result)


async def get_klines(symbol: str, interval: str, limit: int = 100) -> list[dict[str, Any]]:
    intervals = {"5m": ("5", 300), "15m": ("15", 900)}
    if interval not in intervals:
        raise ValueError("Only 5m and 15m Bybit linear candles are supported.")
    clean = symbol.strip().upper()
    if not clean.isalnum() or not clean.endswith("USDT"):
        raise ValueError("Only Bybit USDT linear perpetual symbols are supported.")
    bybit_interval, seconds = intervals[interval]
    result = await _get("/v5/market/kline", {
        "category": "linear", "symbol": clean, "interval": bybit_interval,
        "limit": min(max(int(limit), 55), 200),
    })
    return parse_closed_klines(result, seconds)


async def get_mark_price(symbol: str) -> float:
    clean = symbol.strip().upper()
    result = await _get("/v5/market/tickers", {"category": "linear", "symbol": clean})
    rows = result.get("list")
    if not isinstance(rows, list) or not rows:
        raise BybitMarketDataError("Bybit mark-price ticker is missing.")
    item = next((row for row in rows if row.get("symbol") == clean), None)
    if not isinstance(item, dict):
        raise BybitMarketDataError("Bybit mark-price ticker symbol mismatch.")
    try:
        price = float(item["markPrice"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise BybitMarketDataError("Bybit mark price is invalid.") from exc
    if not (price > 0 and price < float("inf")):
        raise BybitMarketDataError("Bybit mark price must be finite and positive.")
    return price
