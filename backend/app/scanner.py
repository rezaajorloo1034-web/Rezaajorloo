from math import isfinite
from typing import Any


def analyze_orderbook(book: dict[str, Any]) -> dict[str, Any]:
    bids = book.get("bids") or []
    asks = book.get("asks") or []
    symbol = book.get("symbol") or book.get("pair_id")

    if not bids or not asks:
        return {
            "exchange": book.get("exchange"),
            "symbol": symbol,
            "status": "insufficient_data",
            "message": "برای تحلیل، هر دو سمت خرید و فروش باید داده داشته باشند.",
            "trade_signal": None,
        }

    try:
        # Validate the visible top ten levels before calculating depth.
        top_bids = bids[:10]
        top_asks = asks[:10]
        parsed_bids = [
            (float(level["price"]), float(level["amount"]))
            for level in top_bids
        ]
        parsed_asks = [
            (float(level["price"]), float(level["amount"]))
            for level in top_asks
        ]
    except (KeyError, TypeError, ValueError, OverflowError):
        return {
            "exchange": book.get("exchange"),
            "symbol": symbol,
            "status": "invalid_data",
            "trade_signal": None,
            "message": "داده قیمت یا حجم دفتر سفارش ناقص یا غیرعددی است.",
        }

    all_levels = parsed_bids + parsed_asks
    if any(
        not isfinite(price) or not isfinite(amount) or price <= 0 or amount <= 0
        for price, amount in all_levels
    ):
        return {
            "exchange": book.get("exchange"),
            "symbol": symbol,
            "status": "invalid_data",
            "trade_signal": None,
            "message": "قیمت و حجم در ۱۰ ردیف اول باید عددی، متناهی و مثبت باشند.",
        }

    best_bid = max(price for price, _ in parsed_bids)
    best_ask = min(price for price, _ in parsed_asks)

    # A locked (equal) or crossed (bid above ask) book is not ranked.
    if best_bid >= best_ask:
        return {
            "exchange": book.get("exchange"),
            "symbol": symbol,
            "status": "crossed_or_invalid_book",
            "best_bid": best_bid,
            "best_ask": best_ask,
            "trade_signal": None,
            "message": "قیمت خرید برابر یا بالاتر از قیمت فروش است؛ این دفتر سفارش برای رتبه‌بندی معتبر نیست.",
        }

    bid_volume = sum(amount for _, amount in parsed_bids)
    ask_volume = sum(amount for _, amount in parsed_asks)
    mid = (best_bid + best_ask) / 2
    spread_pct = ((best_ask - best_bid) / mid) * 100
    total_volume = bid_volume + ask_volume
    imbalance = ((bid_volume - ask_volume) / total_volume) if total_volume > 0 else None

    return {
        "exchange": book.get("exchange"),
        "symbol": symbol,
        "status": "observed",
        "best_bid": best_bid,
        "best_ask": best_ask,
        "mid_price": mid,
        "spread_percent": round(spread_pct, 10),
        "bid_volume_top10": bid_volume,
        "ask_volume_top10": ask_volume,
        "orderbook_imbalance": round(imbalance, 5) if imbalance is not None else None,
        "trade_signal": None,
        "message": "این فقط شاخص دفتر سفارش است؛ سیگنال خرید/فروش یا تضمین سود نیست.",
    }
