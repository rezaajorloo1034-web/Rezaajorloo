from typing import Any

def analyze_orderbook(book: dict[str, Any]) -> dict[str, Any]:
    bids = book.get("bids") or []
    asks = book.get("asks") or []
    if not bids or not asks:
        return {
            "symbol": book.get("symbol") or book.get("pair_id"),
            "status": "insufficient_data",
            "message": "برای تحلیل، هر دو سمت خرید و فروش باید داده داشته باشند.",
            "trade_signal": None,
        }

    try:
        best_bid = max(float(level["price"]) for level in bids)
        best_ask = min(float(level["price"]) for level in asks)
        bid_volume = sum(float(level.get("amount", 0)) for level in bids[:10])
        ask_volume = sum(float(level.get("amount", 0)) for level in asks[:10])
    except (KeyError, TypeError, ValueError):
        return {"status": "invalid_data", "trade_signal": None}

    if best_bid <= 0 or best_ask <= 0 or best_ask < best_bid:
        return {"status": "crossed_or_invalid_book", "trade_signal": None}

    mid = (best_bid + best_ask) / 2
    spread_pct = ((best_ask - best_bid) / mid) * 100
    total_volume = bid_volume + ask_volume
    imbalance = ((bid_volume - ask_volume) / total_volume) if total_volume > 0 else None

    return {
        "exchange": book.get("exchange"),
        "symbol": book.get("symbol") or book.get("pair_id"),
        "status": "observed",
        "best_bid": best_bid,
        "best_ask": best_ask,
        "mid_price": mid,
        "spread_percent": round(spread_pct, 5),
        "bid_volume_top10": bid_volume,
        "ask_volume_top10": ask_volume,
        "orderbook_imbalance": round(imbalance, 5) if imbalance is not None else None,
        "trade_signal": None,
        "message": "این فقط شاخص دفتر سفارش است؛ سیگنال خرید/فروش یا تضمین سود نیست.",
    }
