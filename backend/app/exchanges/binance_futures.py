"""Public Binance USD-M perpetual futures market data; no private trading API."""
from __future__ import annotations

import asyncio
from typing import Any

import httpx

BASE_URL = "https://fapi.binance.com"


class BinanceFuturesError(RuntimeError):
    pass


async def _get(path: str, params: dict[str, Any] | None = None) -> Any:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=4.0)) as client:
            response = await client.get(f"{BASE_URL}{path}", params=params)
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise BinanceFuturesError(f"Binance USD-M public data failed: {type(exc).__name__}") from exc


def eligible_usdt_perpetuals(exchange_info: dict[str, Any], tickers: list[dict[str, Any]], limit: int = 20) -> list[str]:
    if not isinstance(exchange_info, dict) or not isinstance(exchange_info.get("symbols"), list):
        raise BinanceFuturesError("Invalid Binance futures exchangeInfo schema.")
    active = {
        str(item.get("symbol", "")).upper()
        for item in exchange_info["symbols"]
        if isinstance(item, dict)
        and item.get("status") == "TRADING"
        and item.get("contractType") == "PERPETUAL"
        and item.get("quoteAsset") == "USDT"
        and item.get("marginAsset") == "USDT"
    }
    ranked: list[tuple[float, str]] = []
    for item in tickers if isinstance(tickers, list) else []:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol", "")).upper()
        if symbol not in active:
            continue
        try:
            turnover = float(item.get("quoteVolume", 0))
            price = float(item.get("lastPrice", 0))
        except (TypeError, ValueError, OverflowError):
            continue
        if turnover > 0 and price > 0:
            ranked.append((turnover, symbol))
    ranked.sort(reverse=True)
    return [symbol for _, symbol in ranked[:max(1, min(int(limit), 40))]]


def parse_futures_orderbook(symbol: str, payload: dict[str, Any]) -> dict[str, Any]:
    def parse_levels(key: str) -> list[dict[str, float]]:
        raw = payload.get(key)
        if not isinstance(raw, list):
            return []
        result = []
        for row in raw:
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                continue
            try:
                price, amount = float(row[0]), float(row[1])
            except (TypeError, ValueError, OverflowError):
                continue
            if price > 0 and amount > 0:
                result.append({"price": price, "amount": amount})
        return result

    bids, asks = parse_levels("bids"), parse_levels("asks")
    if not bids or not asks:
        raise BinanceFuturesError(f"Empty or invalid futures order book for {symbol}.")
    bids.sort(key=lambda level: level["price"], reverse=True)
    asks.sort(key=lambda level: level["price"])
    bids, asks = bids[:20], asks[:20]
    return {
        "exchange": "binance",
        "market_type": "usdt_m_perpetual",
        "symbol": symbol,
        "bids": bids,
        "asks": asks,
        "updated_at": payload.get("lastUpdateId"),
        "source": f"{BASE_URL}/fapi/v1/depth",
        "quote_currency": "USDT",
        "short_selling_supported": True,
    }


def parse_mark_price(payload: dict[str, Any], expected_symbol: str) -> float:
    if not isinstance(payload, dict) or str(payload.get("symbol", "")).upper() != expected_symbol.upper():
        raise BinanceFuturesError("Binance mark-price response symbol mismatch.")
    try:
        price = float(payload["markPrice"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise BinanceFuturesError("Invalid Binance mark price.") from exc
    if not (price > 0 and price < float("inf")):
        raise BinanceFuturesError("Non-positive or non-finite Binance mark price.")
    return price


async def get_futures_universe(limit: int = 20) -> list[str]:
    info, tickers = await asyncio.gather(
        _get("/fapi/v1/exchangeInfo"),
        _get("/fapi/v1/ticker/24hr"),
    )
    return eligible_usdt_perpetuals(info, tickers, limit)


async def get_futures_orderbook(symbol: str, limit: int = 20) -> dict[str, Any]:
    clean = symbol.strip().upper()
    if not clean.isalnum() or not clean.endswith("USDT"):
        raise ValueError("Only alphanumeric USDT-M perpetual symbols are supported.")
    payload = await _get("/fapi/v1/depth", {"symbol": clean, "limit": min(max(int(limit), 5), 100)})
    return parse_futures_orderbook(clean, payload)


async def get_futures_klines(symbol: str, interval: str, limit: int = 100) -> list[dict[str, Any]]:
    if interval not in ("5m", "15m"):
        raise ValueError("Only 5m and 15m futures intervals are supported.")
    clean = symbol.strip().upper()
    if not clean.isalnum() or not clean.endswith("USDT"):
        raise ValueError("Only alphanumeric USDT-M perpetual symbols are supported.")
    from .binance import parse_closed_klines
    seconds = 300 if interval == "5m" else 900
    payload = await _get("/fapi/v1/klines", {
        "symbol": clean, "interval": interval, "limit": min(max(int(limit), 55), 500)
    })
    try:
        return parse_closed_klines(payload, seconds)
    except Exception as exc:
        raise BinanceFuturesError(f"Invalid Binance futures kline data: {type(exc).__name__}") from exc


async def get_mark_price(symbol: str) -> float:
    clean = symbol.strip().upper()
    if not clean.isalnum() or not clean.endswith("USDT"):
        raise ValueError("Only alphanumeric USDT-M perpetual symbols are supported.")
    payload = await _get("/fapi/v1/premiumIndex", {"symbol": clean})
    return parse_mark_price(payload, clean)
