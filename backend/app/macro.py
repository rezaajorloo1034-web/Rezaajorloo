"""Read-only Tehran free-market USD context for the paper scanner."""
from __future__ import annotations

import asyncio
import math
import time
from datetime import datetime, timezone
from typing import Any

import httpx

USD_LIVE_URL = "https://nerkhara.com/api/v1/latest/usd.json"
CACHE_TTL_SECONDS = 300
MAX_DATA_AGE_SECONDS = 3 * 60 * 60
_cache: dict[str, Any] | None = None
_cache_at = 0.0
_cache_lock = asyncio.Lock()


def _parse_updated_at(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def build_usd_market_context(payload: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Validate the public quote and classify its reported 24h direction."""
    item = payload.get("item") if isinstance(payload, dict) else None
    if not isinstance(item, dict):
        raise ValueError("ساختار پاسخ نرخ‌آرا معتبر نیست.")
    price = item.get("price")
    change = item.get("change_pct")
    sources = item.get("sources")
    spread = item.get("spread_pct")
    updated = _parse_updated_at(item.get("updated_utc"))
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if not isinstance(price, (int, float)) or not math.isfinite(float(price)) or float(price) <= 0:
        raise ValueError("قیمت دلار نامعتبر است.")
    if not isinstance(change, (int, float)) or not math.isfinite(float(change)):
        raise ValueError("درصد تغییر ۲۴ساعته دلار موجود یا معتبر نیست.")
    if not isinstance(sources, int) or sources < 1:
        raise ValueError("تعداد منابع نرخ دلار معتبر نیست.")
    if updated is None:
        raise ValueError("زمان به‌روزرسانی نرخ دلار موجود نیست.")
    age = (current - updated).total_seconds()
    if age < -300:
        raise ValueError("زمان داده نرخ دلار در آینده قرار دارد.")
    if item.get("stale") is True or age > MAX_DATA_AGE_SECONDS:
        raise ValueError("داده نرخ دلار کهنه است و برای تحلیل استفاده نمی‌شود.")
    spread_value = float(spread) if isinstance(spread, (int, float)) and math.isfinite(float(spread)) else None
    change_value = float(change)
    if change_value >= 0.2:
        trend, label = "rising", "صعودی"
    elif change_value <= -0.2:
        trend, label = "falling", "نزولی"
    else:
        trend, label = "sideways", "کم‌نوسان"
    quality = "high" if sources >= 5 and (spread_value is None or spread_value <= 1.0) else (
        "medium" if sources >= 3 and (spread_value is None or spread_value <= 2.0) else "low"
    )
    return {
        "status": "ok",
        "provider": "NerkhAra",
        "market": "Tehran free market",
        "symbol": "USD/IRT",
        "price_toman": round(float(price), 2),
        "change_24h_percent": round(change_value, 4),
        "trend": trend,
        "trend_label_fa": label,
        "source_count": sources,
        "spread_percent": round(spread_value, 4) if spread_value is not None else None,
        "data_quality": quality,
        "updated_at": updated.isoformat(),
        "age_seconds": max(0, int(age)),
        "decision_use": "context_only",
        "live_trading_enabled": False,
        "note": "نرخ بازار آزاد تهران و تغییر گزارش‌شده ۲۴ساعته است؛ شاخص کمکی است، نه سیگنال مستقل خریدوفروش. کیفیت داده با تعداد منابع و اختلاف قیمت سنجیده می‌شود.",
    }


async def get_usd_market_context() -> dict[str, Any]:
    """Fetch and cache a public USD/IRT quote; failures never stop crypto scanning."""
    global _cache, _cache_at
    async with _cache_lock:
        now_mono = time.monotonic()
        if _cache is not None and now_mono - _cache_at < CACHE_TTL_SECONDS:
            return dict(_cache)
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(6.0), headers={"Accept": "application/json"}) as client:
                response = await client.get(USD_LIVE_URL)
                response.raise_for_status()
                result = build_usd_market_context(response.json())
            _cache = result
            _cache_at = time.monotonic()
            return dict(result)
        except Exception as exc:
            return {
                "status": "unavailable",
                "provider": "NerkhAra",
                "market": "Tehran free market",
                "trend": "unknown",
                "decision_use": "disabled_without_valid_data",
                "live_trading_enabled": False,
                "error": str(exc)[:240],
                "note": "داده معتبر دلار دریافت نشد؛ اسکن رمزارزها بدون شاخص دلار ادامه می‌یابد و هیچ داده کهنه‌ای جایگزین نمی‌شود.",
            }
