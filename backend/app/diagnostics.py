"""Read-only, bounded diagnostics for Render-to-Nobitex public connectivity."""
import asyncio
import time
from datetime import datetime, timezone
from typing import Any, Callable

import httpx
from fastapi import APIRouter

from .exchanges.nobitex import BASE_URL

router = APIRouter()
_CACHE_TTL_SECONDS = 45
_cache_lock = asyncio.Lock()
_cached_at = 0.0
_cached_result: dict[str, Any] | None = None


def _validate_orderbook(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        return {"ok": False, "error_code": "api_status_not_ok"}
    bids = payload.get("bids")
    asks = payload.get("asks")
    if not isinstance(bids, list) or not isinstance(asks, list):
        return {"ok": False, "error_code": "unexpected_api_shape"}
    return {"ok": True, "bid_levels": len(bids), "ask_levels": len(asks)}


def _validate_all_orderbooks(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        return {"ok": False, "error_code": "api_status_not_ok"}
    symbols = [key for key, value in payload.items() if key != "status" and isinstance(value, dict)]
    if not symbols:
        return {"ok": False, "error_code": "empty_market_list"}
    return {"ok": True, "market_count": len(symbols), "btcirt_present": "BTCIRT" in payload}


def _validate_candles(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("s") != "ok":
        return {"ok": False, "error_code": "candle_api_status_not_ok"}
    fields = [payload.get(key) for key in ("t", "o", "h", "l", "c", "v")]
    if any(not isinstance(field, list) for field in fields):
        return {"ok": False, "error_code": "unexpected_candle_shape"}
    lengths = {len(field) for field in fields}
    if len(lengths) != 1 or not lengths or next(iter(lengths)) == 0:
        return {"ok": False, "error_code": "empty_or_mismatched_candles"}
    return {"ok": True, "candle_count": len(fields[0]), "resolution": "5m"}


async def _probe(
    client: httpx.AsyncClient,
    name: str,
    path: str,
    validator: Callable[[Any], dict[str, Any]],
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    started = time.perf_counter()
    result: dict[str, Any] = {"name": name, "ok": False}
    try:
        response = await client.get(f"{BASE_URL}{path}", params=params)
        result["http_status"] = response.status_code
        if response.status_code < 200 or response.status_code >= 300:
            result["error_code"] = "http_status_error"
        else:
            try:
                payload = response.json()
            except ValueError:
                result["error_code"] = "invalid_json"
            else:
                result.update(validator(payload))
    except httpx.TimeoutException:
        result["error_code"] = "timeout"
    except httpx.ConnectError:
        result["error_code"] = "connection_error"
    except httpx.HTTPError:
        result["error_code"] = "network_error"
    except Exception:
        # Never return exception text, URLs, headers, or environment details.
        result["error_code"] = "unexpected_probe_error"
    result["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return result


async def _run_checks() -> dict[str, Any]:
    timeout = httpx.Timeout(8.0, connect=4.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        orderbook = await _probe(
            client, "single_orderbook", "/v3/orderbook/BTCIRT", _validate_orderbook
        )
        all_books = await _probe(
            client, "all_orderbooks", "/v3/orderbook/all", _validate_all_orderbooks
        )
        candles = await _probe(
            client,
            "candle_history_5m",
            "/market/udf/history",
            _validate_candles,
            params={"symbol": "BTCIRT", "resolution": "5", "to": int(time.time()), "countback": 60},
        )

    checks = [orderbook, all_books, candles]
    return {
        "service": "nobitex_public_api",
        "base_host": "apiv2.nobitex.ir",
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "checks": checks,
        "all_checks_passed": all(item.get("ok") for item in checks),
        "trading_mode": "paper",
        "live_trading_enabled": False,
        "read_only": True,
        "note": "این آزمایش فقط اتصال و شکل پاسخ عمومی را بررسی می‌کند؛ هیچ سفارش یا تغییری در حساب ثبت نمی‌کند.",
    }


@router.get("/diagnostics/nobitex")
async def nobitex_connectivity_diagnostics():
    """Check only three fixed public endpoints; results are cached to limit outbound calls."""
    global _cached_at, _cached_result
    async with _cache_lock:
        now = time.monotonic()
        if _cached_result is not None and now - _cached_at < _CACHE_TTL_SECONDS:
            cached = dict(_cached_result)
            cached["cache_hit"] = True
            return cached
        result = await _run_checks()
        _cached_result = result
        _cached_at = time.monotonic()
        response = dict(result)
        response["cache_hit"] = False
        return response
