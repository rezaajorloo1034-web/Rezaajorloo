"""Provisional public-only Ramzinex adapter.

The public pairs endpoint has been observed returning its pair list directly
inside the top-level "data" field. Order-book response parsing remains
defensive until its live schema is verified.
No private endpoints, credentials, orders, or withdrawals are implemented.
"""
from typing import Any
import httpx
import logging

BASE_URL = "https://publicapi.ramzinex.com"
API_VERSION = "v1.0"
logger = logging.getLogger(__name__)


class ExchangeDataError(RuntimeError):
    pass


async def _get(path: str) -> dict[str, Any]:
    url = f"{BASE_URL}{path}"
    timeout = httpx.Timeout(8.0, connect=4.0)
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; HamrahTrader/0.4; +https://ramzinex.com)",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "fa-IR,fa;q=0.9,en-US;q=0.8,en;q=0.7",
            "Referer": "https://ramzinex.com/",
            "Origin": "https://ramzinex.com",
        }
        async with httpx.AsyncClient(timeout=timeout, headers=headers, follow_redirects=True) as client:
            response = await client.get(url)
            response.raise_for_status()
            payload = response.json()
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        body_preview = exc.response.text[:400].replace("\\n", " ")
        logger.warning(
            "Ramzinex returned HTTP %s for public endpoint; response=%s",
            status_code,
            body_preview,
        )
        raise ExchangeDataError(
            f"دریافت اطلاعات عمومی از رمزینکس ناموفق بود (HTTP {status_code})."
        ) from exc
    except httpx.TimeoutException as exc:
        logger.warning("Timed out while requesting Ramzinex public endpoint")
        raise ExchangeDataError(
            "دریافت اطلاعات عمومی از رمزینکس ناموفق بود (timeout)."
        ) from exc
    except httpx.HTTPError as exc:
        logger.warning("Network error while requesting Ramzinex: %s", type(exc).__name__)
        raise ExchangeDataError(
            f"ارتباط با رمزینکس ناموفق بود ({type(exc).__name__})."
        ) from exc
    except ValueError as exc:
        logger.warning("Invalid JSON received from Ramzinex public endpoint")
        raise ExchangeDataError("پاسخ رمزینکس JSON معتبر نیست.") from exc
    if not isinstance(payload, dict):
        raise ExchangeDataError("ساختار پاسخ رمزینکس معتبر نیست.")
    return payload


def _data(payload: dict[str, Any]) -> dict[str, Any]:
    data = payload.get("data", payload.get("result", payload))
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]
    if not isinstance(data, dict):
        raise ExchangeDataError("ساختار داده دفتر سفارش رمزینکس قابل تشخیص نیست.")
    status = payload.get("status")
    if status not in (None, 0, "0", "ok", "success"):
        raise ExchangeDataError("رمزینکس پاسخ موفق برنگرداند.")
    return data


async def get_pairs() -> list[dict[str, Any]]:
    payload = await _get(f"/exchange/api/{API_VERSION}/exchange/pairs")
    status = payload.get("status")
    if status not in (None, 0, "0", "ok", "success"):
        raise ExchangeDataError("رمزینکس پاسخ موفق برنگرداند.")

    # The observed public endpoint returns data as a list, not {pairs: [...]}.
    data: Any = payload.get("data", payload.get("result", payload))
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        data = data["data"]
    if isinstance(data, dict):
        data = data.get("pairs", data.get("items", []))
    if not isinstance(data, list):
        raise ExchangeDataError("فهرست بازارهای رمزینکس معتبر نیست.")
    return [pair for pair in data if isinstance(pair, dict)]


async def get_orderbook(pair_id: int) -> dict[str, Any]:
    if pair_id <= 0:
        raise ValueError("شناسه بازار باید عددی مثبت باشد.")
    payload = await _get(
        f"/exchange/api/{API_VERSION}/exchange/orderbooks/{pair_id}/buys_sells"
    )
    data = _data(payload)

    def levels(*keys: str) -> list[dict[str, float]]:
        raw: Any = []
        for key in keys:
            if key in data:
                raw = data[key]
                break
        output: list[dict[str, float]] = []
        if not isinstance(raw, list):
            return output
        for item in raw:
            try:
                if isinstance(item, dict):
                    price = item.get("price")
                    amount = item.get("amount", item.get("volume"))
                elif isinstance(item, (list, tuple)) and len(item) >= 2:
                    price, amount = item[0], item[1]
                else:
                    continue
                output.append({"price": float(price), "amount": float(amount)})
            except (TypeError, ValueError):
                continue
        return output

    buys = levels("buys", "buy")
    sells = levels("sells", "sell")
    return {
        "exchange": "ramzinex",
        "pair_id": pair_id,
        "currency_note": "واحد قیمت خام مطابق پاسخ صرافی است؛ پیش از نمایش نهایی باید از مشخصات جفت‌ارز تأیید شود.",
        "bids": sorted(buys, key=lambda level: level["price"], reverse=True)[:20],
        "asks": sorted(sells, key=lambda level: level["price"])[:20],
        "source": f"{BASE_URL}/exchange/api/{API_VERSION}/exchange/orderbooks/{pair_id}/buys_sells",
        "verification": "provisional_public_endpoint_observed_orderbook_schema_unverified",
    }
