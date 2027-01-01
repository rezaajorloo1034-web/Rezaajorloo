from typing import Any
import httpx

BASE_URL = "https://apiv2.nobitex.ir"

class ExchangeDataError(RuntimeError):
    pass

async def get_orderbook(symbol: str) -> dict[str, Any]:
    clean_symbol = symbol.upper().strip()
    if not clean_symbol or len(clean_symbol) > 24 or not all(ch.isalnum() or ch == '_' for ch in clean_symbol):
        raise ValueError("نماد بازار معتبر نیست.")
    url = f"{BASE_URL}/v3/orderbook/{clean_symbol}"
    timeout = httpx.Timeout(8.0, connect=4.0)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(url)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ExchangeDataError("دریافت اطلاعات عمومی از نوبیتکس ناموفق بود.") from exc

    if payload.get("status") != "ok":
        raise ExchangeDataError("نوبیتکس پاسخ موفق برنگرداند.")

    def levels(name: str) -> list[dict[str, float]]:
        result = []
        for item in payload.get(name, []):
            if not isinstance(item, list) or len(item) < 2:
                continue
            try:
                result.append({"price": float(item[0]), "amount": float(item[1])})
            except (TypeError, ValueError):
                continue
        return result

    # Order-book prices for IRT markets are in rial; normalize to toman.
    divisor = 10.0 if clean_symbol.endswith("IRT") else 1.0
    asks = levels("asks")
    bids = levels("bids")
    for level in asks + bids:
        level["price"] = level["price"] / divisor

    last = payload.get("lastTradePrice")
    try:
        last_price = float(last) / divisor if last is not None else None
    except (TypeError, ValueError):
        last_price = None

    return {
        "exchange": "nobitex",
        "symbol": clean_symbol,
        "currency_note": "قیمت دفتر سفارش بازارهای IRT از ریال به تومان تبدیل شده است.",
        "last_price": last_price,
        "asks": sorted(asks, key=lambda level: level["price"])[:20],
        "bids": sorted(bids, key=lambda level: level["price"], reverse=True)[:20],
        "updated_at": payload.get("lastUpdate"),
        "source": url,
    }


async def get_all_orderbooks() -> dict[str, dict[str, Any]]:
    """Fetch all public Nobitex order books in one read-only request."""
    url = f"{BASE_URL}/v3/orderbook/all"
    timeout = httpx.Timeout(15.0, connect=5.0)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(url)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ExchangeDataError("دریافت فهرست دفتر سفارش‌های عمومی نوبیتکس ناموفق بود.") from exc

    if not isinstance(payload, dict) or payload.get("status") != "ok":
        raise ExchangeDataError("نوبیتکس پاسخ معتبر برای دفتر سفارش همه بازارها برنگرداند.")

    books: dict[str, dict[str, Any]] = {}
    for symbol, raw in payload.items():
        if symbol == "status" or not isinstance(raw, dict):
            continue

        def parse_levels(name: str) -> list[dict[str, float]]:
            parsed = []
            for item in raw.get(name, []):
                if not isinstance(item, list) or len(item) < 2:
                    continue
                try:
                    parsed.append({"price": float(item[0]), "amount": float(item[1])})
                except (TypeError, ValueError):
                    continue
            return parsed

        # Order-book prices for IRT markets are in rial; normalize to toman.
        divisor = 10.0 if symbol.upper().endswith("IRT") else 1.0
        asks = parse_levels("asks")
        bids = parse_levels("bids")
        for level in asks + bids:
            level["price"] /= divisor
        books[symbol.upper()] = {
            "exchange": "nobitex",
            "symbol": symbol.upper(),
            "currency_note": "قیمت دفتر سفارش بازارهای IRT از ریال به تومان تبدیل شده است.",
            "last_price": None,
            "asks": sorted(asks, key=lambda level: level["price"])[:20],
            "bids": sorted(bids, key=lambda level: level["price"], reverse=True)[:20],
            "updated_at": raw.get("lastUpdate"),
            "source": url,
        }
    if not books:
        raise ExchangeDataError("در پاسخ نوبیتکس هیچ دفتر سفارش معتبری پیدا نشد.")
    return books


async def get_ohlc_history(symbol: str, resolution: str = "60", countback: int = 120) -> list[dict[str, Any]]:
    """Fetch public OHLCV candles; Nobitex UDF prices are already in toman for IRT markets."""
    import time

    clean_symbol = symbol.upper().strip()
    allowed_resolutions = {"1", "5", "15", "30", "60", "180", "240", "360", "720", "D", "2D", "3D"}
    if not clean_symbol or len(clean_symbol) > 24 or not all(ch.isalnum() or ch == '_' for ch in clean_symbol):
        raise ValueError("نماد بازار معتبر نیست.")
    if resolution not in allowed_resolutions:
        raise ValueError("بازه زمانی کندل پشتیبانی نمی‌شود.")
    if countback < 55 or countback > 500:
        raise ValueError("تعداد کندل باید بین ۵۵ تا ۵۰۰ باشد.")

    url = f"{BASE_URL}/market/udf/history"
    params = {"symbol": clean_symbol, "resolution": resolution, "to": int(time.time()), "countback": countback}
    timeout = httpx.Timeout(12.0, connect=5.0)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(url, params=params)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ExchangeDataError("دریافت تاریخچه کندل‌های عمومی نوبیتکس ناموفق بود.") from exc

    if payload.get("s") != "ok":
        raise ExchangeDataError(f"تاریخچه کندل در دسترس نیست: {payload.get('errmsg', payload.get('s', 'unknown'))}")

    fields = [payload.get(key) or [] for key in ("t", "o", "h", "l", "c", "v")]
    if not fields or not fields[0] or len({len(field) for field in fields}) != 1:
        raise ExchangeDataError("ساختار تاریخچه کندل نوبیتکس ناقص است.")

    candles = []
    try:
        for timestamp, open_price, high, low, close, volume in zip(*fields):
            candles.append({
                "time": int(timestamp),
                # UDF OHLC prices are already toman for IRT markets.
                "open": float(open_price),
                "high": float(high),
                "low": float(low),
                "close": float(close),
                "volume": float(volume),
            })
    except (TypeError, ValueError, OverflowError) as exc:
        raise ExchangeDataError("مقادیر تاریخچه کندل نوبیتکس معتبر نیستند.") from exc

    candles.sort(key=lambda candle: candle["time"])
    return candles
