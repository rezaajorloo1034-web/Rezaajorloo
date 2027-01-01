"""Public Kraken Derivatives market-data adapter. No API credentials or private endpoints."""
from __future__ import annotations

import time
from typing import Any

import httpx

REST_BASE = "https://futures.kraken.com/derivatives/api/v3"
CHART_BASE = "https://futures.kraken.com/api/charts/v1"


class KrakenFuturesError(RuntimeError):
    pass


async def _get(url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=4.0)) as client:
            response = await client.get(url, params=params)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise KrakenFuturesError(f"Kraken public futures data failed: {type(exc).__name__}") from exc
    if not isinstance(payload, dict) or payload.get("result") not in (None, "success"):
        raise KrakenFuturesError("Kraken returned an unsuccessful or malformed public-data response.")
    return payload


def eligible_perpetuals(payload: dict[str, Any], limit: int = 20) -> list[str]:
    tickers = payload.get("tickers")
    if not isinstance(tickers, list):
        raise KrakenFuturesError("Kraken ticker response has no tickers array.")
    ranked = []
    for item in tickers:
        if not isinstance(item, dict) or item.get("tag") != "perpetual":
            continue
        symbol = str(item.get("symbol", "")).upper()
        pair = str(item.get("pair", "")).upper()
        if not symbol.startswith(("PF_", "PI_")) or not pair.endswith(":USD"):
            continue
        if item.get("suspended") is True:
            continue
        try:
            turnover = float(item.get("volumeQuote") or 0)
            bid, ask = float(item.get("bid") or 0), float(item.get("ask") or 0)
            mark = float(item.get("markPrice") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if turnover > 0 and bid > 0 and ask > bid and mark > 0:
            ranked.append((turnover, symbol))
    ranked.sort(reverse=True)
    selected = [symbol for _, symbol in ranked[:max(1, min(int(limit), 30))]]
    # Keep liquid precious-metal and energy perps visible even when outside the
    # top-volume crypto universe. These are derivatives, not spot XAU/XAG prices.
    always_watch = ("PI_XBTUSD", "PI_ETHUSD", "PF_XAUUSD", "PF_XAGUSD", "PF_WTIOILUSD", "PF_BRENTOILUSD")
    available = {symbol for _, symbol in ranked}
    for symbol in always_watch:
        if symbol in available and symbol not in selected:
            selected.append(symbol)
    return selected


def parse_orderbook(symbol: str, payload: dict[str, Any]) -> dict[str, Any]:
    book = payload.get("orderBook")
    if not isinstance(book, dict):
        raise KrakenFuturesError("Kraken orderbook response has no orderBook object.")
    def levels(key: str) -> list[dict[str, float]]:
        raw = book.get(key)
        if not isinstance(raw, list):
            return []
        out = []
        # Kraken's REST book can arrive with bid levels ordered from the
        # least competitive level upward. Parse the full side before selecting
        # depth; truncating the first 20 can discard the actual best bid.
        for row in raw:
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                continue
            try:
                price, amount = float(row[0]), float(row[1])
            except (TypeError, ValueError, OverflowError):
                continue
            if price > 0 and amount > 0:
                out.append({"price": price, "amount": amount})
        return out
    bids, asks = levels("bids"), levels("asks")
    if not bids or not asks:
        raise KrakenFuturesError(f"Kraken orderbook for {symbol} is empty or malformed.")
    # Normalize best executable prices to index zero regardless of provider
    # ordering: highest bid first, lowest ask first. Keep only useful depth.
    bids.sort(key=lambda level: level["price"], reverse=True)
    asks.sort(key=lambda level: level["price"])
    bids, asks = bids[:20], asks[:20]
    return {
        "exchange": "kraken",
        "market_type": "derivatives_perpetual",
        "symbol": symbol,
        "bids": bids,
        "asks": asks,
        "quote_currency": "USD",
        "contract_type": "inverse" if symbol.startswith("PI_") else "linear",
        "contract_size": 1.0,
        "short_selling_supported": True,
    }


def parse_mark_price(payload: dict[str, Any], symbol: str) -> float:
    ticker = payload.get("ticker")
    if ticker is None and isinstance(payload.get("tickers"), list):
        ticker = next((item for item in payload["tickers"] if item.get("symbol") == symbol), None)
    if not isinstance(ticker, dict) or ticker.get("symbol") != symbol:
        raise KrakenFuturesError("Kraken mark-price response symbol mismatch.")
    try:
        price = float(ticker["markPrice"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise KrakenFuturesError("Kraken mark price is missing or invalid.") from exc
    if not (price > 0 and price < float("inf")):
        raise KrakenFuturesError("Kraken mark price must be finite and positive.")
    return price


def parse_closed_candles(payload: dict[str, Any], interval_seconds: int, now_ms: int | None = None) -> list[dict[str, Any]]:
    raw = payload.get("candles")
    if not isinstance(raw, list):
        raise KrakenFuturesError("Kraken chart response has no candles array.")
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    candles = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        try:
            start_ms = int(row["time"])
            if start_ms + interval_seconds * 1000 > now_ms:
                continue
            candles.append({
                "time": start_ms // 1000,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row.get("volume") or 0),
            })
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    candles.sort(key=lambda item: item["time"])
    for candle in candles:
        if not all(candle[key] > 0 for key in ("open", "high", "low", "close")) or candle["volume"] <= 0:
            raise KrakenFuturesError("Kraken candles contain invalid OHLCV values.")
        if candle["high"] < max(candle["open"], candle["close"], candle["low"]):
            raise KrakenFuturesError("Kraken candle has inconsistent OHLC values.")
        if candle["low"] > min(candle["open"], candle["close"], candle["high"]):
            raise KrakenFuturesError("Kraken candle has inconsistent OHLC values.")
    if any(b["time"] - a["time"] != interval_seconds for a, b in zip(candles, candles[1:])):
        raise KrakenFuturesError("Kraken candle history contains missing intervals.")
    return candles


def parse_ticker(payload: dict[str, Any], symbol: str) -> dict[str, float]:
    """Normalize a single-contract ticker snapshot for orderbook cross-checks."""
    ticker = payload.get("ticker")
    if not isinstance(ticker, dict) or str(ticker.get("symbol", "")).upper() != symbol.upper():
        raise KrakenFuturesError("Kraken ticker response symbol mismatch.")
    try:
        bid = float(ticker["bid"])
        ask = float(ticker["ask"])
        mark = float(ticker["markPrice"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise KrakenFuturesError("Kraken ticker bid/ask/mark is missing or invalid.") from exc
    if not all(value > 0 and value < float("inf") for value in (bid, ask, mark)) or ask < bid:
        raise KrakenFuturesError("Kraken ticker contains invalid bid/ask/mark prices.")
    return {"bid": bid, "ask": ask, "mark": mark}


async def get_universe_snapshot(limit: int = 20) -> tuple[list[str], dict[str, dict[str, float]]]:
    payload = await _get(f"{REST_BASE}/tickers")
    tickers = payload.get("tickers")
    if not isinstance(tickers, list):
        raise KrakenFuturesError("Kraken ticker response has no tickers array.")
    snapshot = {}
    for item in tickers:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol", "")).upper()
        try:
            bid, ask, mark = float(item.get("bid") or 0), float(item.get("ask") or 0), float(item.get("markPrice") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if bid > 0 and ask >= bid and mark > 0:
            snapshot[symbol] = {"bid": bid, "ask": ask, "mark": mark}
    return eligible_perpetuals(payload, limit), snapshot


async def get_universe(limit: int = 20) -> list[str]:
    symbols, _ = await get_universe_snapshot(limit)
    return symbols


async def get_orderbook(symbol: str) -> dict[str, Any]:
    clean = symbol.strip().upper()
    if not clean.startswith(("PF_", "PI_")) or not clean.replace("_", "").isalnum():
        raise ValueError("Only Kraken PF_/PI_ perpetual futures symbols are supported.")
    payload = await _get(f"{REST_BASE}/orderbook", {"symbol": clean})
    return parse_orderbook(clean, payload)


async def get_candles(symbol: str, interval: str, count: int = 100) -> list[dict[str, Any]]:
    intervals = {"5m": (300, "5m"), "15m": (900, "15m")}
    if interval not in intervals:
        raise ValueError("Only 5m and 15m Kraken futures candles are supported.")
    clean = symbol.strip().upper()
    if not clean.startswith(("PF_", "PI_")) or not clean.replace("_", "").isalnum():
        raise ValueError("Only Kraken PF_/PI_ perpetual futures symbols are supported.")
    seconds, resolution = intervals[interval]
    payload = await _get(f"{CHART_BASE}/trade/{clean}/{resolution}", {"count": min(max(int(count), 55), 200)})
    return parse_closed_candles(payload, seconds)


async def get_mark_price(symbol: str) -> float:
    clean = symbol.strip().upper()
    payload = await _get(f"{REST_BASE}/tickers")
    return parse_mark_price(payload, clean)
