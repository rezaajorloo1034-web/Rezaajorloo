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
        top_bids = bids[:10]
        top_asks = asks[:10]
        parsed_bids = [(float(level["price"]), float(level["amount"])) for level in top_bids]
        parsed_asks = [(float(level["price"]), float(level["amount"])) for level in top_asks]
    except (KeyError, TypeError, ValueError, OverflowError):
        return {
            "exchange": book.get("exchange"),
            "symbol": symbol,
            "status": "invalid_data",
            "trade_signal": None,
            "message": "داده قیمت یا حجم دفتر سفارش ناقص یا غیرعددی است.",
        }

    all_levels = parsed_bids + parsed_asks
    if any(not isfinite(price) or not isfinite(amount) or price <= 0 or amount <= 0
           for price, amount in all_levels):
        return {
            "exchange": book.get("exchange"),
            "symbol": symbol,
            "status": "invalid_data",
            "trade_signal": None,
            "message": "قیمت و حجم در ۱۰ ردیف اول باید عددی، متناهی و مثبت باشند.",
        }

    best_bid = max(price for price, _ in parsed_bids)
    best_ask = min(price for price, _ in parsed_asks)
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
    bid_notional = sum(price * amount for price, amount in parsed_bids)
    ask_notional = sum(price * amount for price, amount in parsed_asks)
    mid = (best_bid + best_ask) / 2
    spread_pct = ((best_ask - best_bid) / mid) * 100

    total_volume = bid_volume + ask_volume
    volume_imbalance = ((bid_volume - ask_volume) / total_volume) if total_volume else None
    total_notional = bid_notional + ask_notional
    notional_imbalance = ((bid_notional - ask_notional) / total_notional) if total_notional else None

    best_bid_amount = sum(amount for price, amount in parsed_bids if price == best_bid)
    best_ask_amount = sum(amount for price, amount in parsed_asks if price == best_ask)
    top_total = best_bid_amount + best_ask_amount
    top_imbalance = ((best_bid_amount - best_ask_amount) / top_total) if top_total else None

    if notional_imbalance is None or abs(notional_imbalance) < 0.15:
        pressure = "balanced"
        pressure_label = "تعادل نسبی سفارش‌ها"
    elif notional_imbalance > 0:
        pressure = "buy_side"
        pressure_label = "غلبه حجم ریالی سفارش‌های خرید"
    else:
        pressure = "sell_side"
        pressure_label = "غلبه حجم ریالی سفارش‌های فروش"

    return {
        "exchange": book.get("exchange"),
        "symbol": symbol,
        "status": "observed",
        "best_bid": best_bid,
        "best_ask": best_ask,
        "mid_price": mid,
        "spread_percent": round(spread_pct, 10),
        "spread_basis_points": round(spread_pct * 100, 5),
        "bid_volume_top10": bid_volume,
        "ask_volume_top10": ask_volume,
        "bid_notional_top10": round(bid_notional, 2),
        "ask_notional_top10": round(ask_notional, 2),
        "min_side_notional_top10": round(min(bid_notional, ask_notional), 2),
        "orderbook_imbalance": round(volume_imbalance, 5) if volume_imbalance is not None else None,
        "notional_imbalance": round(notional_imbalance, 5) if notional_imbalance is not None else None,
        "top_level_imbalance": round(top_imbalance, 5) if top_imbalance is not None else None,
        "orderbook_pressure": pressure,
        "orderbook_pressure_label": pressure_label,
        "trade_signal": None,
        "message": "فشار دفتر سفارش فقط یک شاخص کوتاه‌مدت است؛ سیگنال خرید/فروش یا تضمین سود نیست و ممکن است سفارش‌ها لغو شوند.",
    }
