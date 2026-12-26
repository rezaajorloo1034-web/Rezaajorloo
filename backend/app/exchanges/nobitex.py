from typing import Any
import httpx

BASE_URL = "https://apiv2.nobitex.ir"

class ExchangeDataError(RuntimeError):
    pass

async def get_orderbook(symbol: str) -> dict[str, Any]:
    clean_symbol = symbol.upper().strip()
    if not clean_symbol or len(clean_symbol) > 24 or not clean_symbol.isalnum():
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

    # IRT market prices are returned in rial. Convert to toman for display.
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
        "currency_note": "قیمت بازارهای IRT به تومان تبدیل شده است؛ مقدار خام صرافی ریال است.",
        "last_price": last_price,
        "asks": asks[:20],
        "bids": bids[:20],
        "updated_at": payload.get("lastUpdate"),
        "source": url,
    }
