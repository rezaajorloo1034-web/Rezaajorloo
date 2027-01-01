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
        # Normalize defensively at the analysis boundary as well: adapters
        # may differ in raw ordering, but spread/depth must always use the
        # highest bids and lowest asks, not whichever rows arrived first.
        parsed_bids = [(float(level["price"]), float(level["amount"])) for level in bids]
        parsed_asks = [(float(level["price"]), float(level["amount"])) for level in asks]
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

    parsed_bids = sorted(parsed_bids, key=lambda level: level[0], reverse=True)[:10]
    parsed_asks = sorted(parsed_asks, key=lambda level: level[0])[:10]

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


def _ema(values: list[float], period: int) -> float:
    multiplier = 2.0 / (period + 1.0)
    value = values[0]
    for price in values[1:]:
        value = (price - value) * multiplier + value
    return value


def _rsi(values: list[float], period: int = 14) -> float | None:
    if len(values) <= period:
        return None
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(change, 0.0) for change in changes]
    losses = [max(-change, 0.0) for change in changes]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for gain, loss in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    relative_strength = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + relative_strength))


def analyze_candles(
    candles: list[dict[str, Any]],
    risk_budget_toman: float = 200_000.0,
    available_cash_toman: float | None = None,
    available_risk_budget_toman: float | None = None,
    entry_price_override: float | None = None,
    max_position_value_toman: float | None = None,
    fee_percent_per_side: float = 0.25,
    slippage_buffer_percent: float = 0.1,
    expected_interval_seconds: int | None = None,
    risk_safety_factor: float = 1.0,
    calculate_position_size: bool = True,
) -> dict[str, Any]:
    """Technical snapshot from chronological OHLCV candles; never emits an execution order."""
    if len(candles) < 55:
        return {
            "status": "insufficient_history",
            "candle_count": len(candles),
            "trade_signal": None,
            "message": "برای تحلیل روند حداقل ۵۵ کندل معتبر لازم است.",
        }

    try:
        opens = [float(item["open"]) for item in candles]
        closes = [float(item["close"]) for item in candles]
        highs = [float(item["high"]) for item in candles]
        lows = [float(item["low"]) for item in candles]
        volumes = [float(item.get("volume", 0.0)) for item in candles]
        times = [int(item["time"]) for item in candles]
    except (KeyError, TypeError, ValueError, OverflowError):
        return {"status": "invalid_data", "trade_signal": None, "message": "ساختار کندل‌ها معتبر نیست."}

    if any(not isfinite(value) for value in opens + closes + highs + lows + volumes):
        return {"status": "invalid_data", "trade_signal": None, "message": "کندل شامل مقدار غیرمتناهی است."}
    if any(timestamp <= 0 for timestamp in times):
        return {"status": "invalid_data", "trade_signal": None, "message": "زمان کندل باید مثبت باشد."}
    if any(later <= earlier for earlier, later in zip(times, times[1:])):
        return {"status": "invalid_data", "trade_signal": None, "message": "زمان کندل‌ها باید یکتا و به‌ترتیب صعودی باشد؛ داده تکراری یا نامرتب رد شد."}
    if any(value <= 0 for value in opens + closes + highs + lows) or any(value < 0 for value in volumes):
        return {"status": "invalid_data", "trade_signal": None, "message": "قیمت‌های OHLC باید مثبت و حجم‌ها نامنفی باشند."}
    if any(high < low or high < max(open_price, close) or low > min(open_price, close)
           for open_price, high, low, close in zip(opens, highs, lows, closes)):
        return {"status": "invalid_data", "trade_signal": None, "message": "ساختار OHLC ناسازگار است؛ باز و بسته‌شدن باید داخل بازه کمینه و بیشینه باشند."}
    if expected_interval_seconds is not None:
        if expected_interval_seconds <= 0:
            return {"status": "invalid_data", "trade_signal": None, "message": "بازه زمانی کندل نامعتبر است."}
        if any(timestamp % expected_interval_seconds != 0 for timestamp in times):
            return {"status": "invalid_data", "trade_signal": None, "message": "زمان شروع کندل با مرز بازه زمانی مورد انتظار هم‌تراز نیست."}
        if any(later - earlier != expected_interval_seconds for earlier, later in zip(times, times[1:])):
            return {"status": "invalid_data", "trade_signal": None, "message": "بین کندل‌ها فاصله یا پرش زمانی وجود دارد؛ تحلیل متوقف شد."}
    if not isfinite(risk_safety_factor) or not 0 < risk_safety_factor <= 1:
        return {"status": "invalid_data", "trade_signal": None, "message": "ضریب حاشیه اطمینان ریسک باید بیشتر از صفر و حداکثر یک باشد."}

    ema20 = _ema(closes[-min(len(closes), 100):], 20)
    ema50 = _ema(closes[-min(len(closes), 200):], 50)
    rsi14 = _rsi(closes, 14)

    true_ranges = []
    for index in range(1, len(candles)):
        true_ranges.append(max(
            highs[index] - lows[index],
            abs(highs[index] - closes[index - 1]),
            abs(lows[index] - closes[index - 1]),
        ))
    atr14 = sum(true_ranges[-14:]) / min(14, len(true_ranges)) if true_ranges else None

    last_close = closes[-1]
    previous_close = closes[-2]
    change_pct = ((last_close - previous_close) / previous_close) * 100
    recent_volumes = volumes[-21:-1]
    average_volume = sum(recent_volumes) / len(recent_volumes) if recent_volumes else 0.0
    volume_ratio = (volumes[-1] / average_volume) if average_volume > 0 else None
    nonzero_recent_count = sum(1 for volume in recent_volumes if volume > 0)
    last_nonzero_candle_age = next(
        (age for age, volume in enumerate(reversed(volumes)) if volume > 0),
        None,
    )
    volume_diagnostics = {
        "latest_candle_volume": round(volumes[-1], 12),
        "previous_20_average_volume": round(average_volume, 12),
        "previous_20_nonzero_candle_count": nonzero_recent_count,
        "previous_20_zero_candle_count": len(recent_volumes) - nonzero_recent_count,
        "last_nonzero_candle_age": last_nonzero_candle_age,
    }

    # A technically calculated result is not necessarily safe to score.
    # Reject flat/no-range candles (no usable ATR) and a zero-volume latest
    # candle or zero-volume recent baseline before any setup can be confirmed.
    if atr14 is None or atr14 <= 0:
        return {
            "status": "insufficient_data",
            "candle_count": len(candles),
            "trade_signal": None,
            "message": "دامنه نوسان معتبر نیست (ATR صفر یا ناموجود)؛ این نماد از امتیازدهی و تأیید ورود کنار گذاشته شد.",
            "data_quality_flags": ["non_positive_atr"],
        }
    latest_volume_is_zero = volumes[-1] <= 0
    baseline_volume_is_zero = average_volume <= 0
    if latest_volume_is_zero or baseline_volume_is_zero:
        flags = ["zero_latest_or_baseline_volume"]
        if latest_volume_is_zero:
            flags.append("zero_latest_volume")
        if baseline_volume_is_zero:
            flags.append("zero_baseline_volume")
        if latest_volume_is_zero and baseline_volume_is_zero:
            message = "حجم کندل آخر و هر ۲۰ کندل مبنای مقایسه صفر است؛ احتمال کم‌معامله‌بودن نماد یا نبود داده حجم وجود دارد."
        elif latest_volume_is_zero:
            message = "حجم آخرین کندل بسته‌شده صفر است؛ میانگین ۲۰ کندل قبل مثبت است و این تایم‌فریم برای تأیید ورود کنار گذاشته شد."
        else:
            message = "حجم هر ۲۰ کندل مبنای مقایسه صفر است؛ نسبت حجم قابل اتکا نیست و این تایم‌فریم برای تأیید ورود کنار گذاشته شد."
        return {
            "status": "insufficient_data",
            "candle_count": len(candles),
            "trade_signal": None,
            "message": message,
            "data_quality_flags": flags,
            "volume_diagnostics": volume_diagnostics,
        }
    # Extreme ratios are more likely to reflect a near-zero baseline or a bad
    # exchange candle than a reliable momentum signal. Keep them out of scoring.
    if volume_ratio is not None and volume_ratio > 20:
        return {
            "status": "insufficient_data",
            "candle_count": len(candles),
            "trade_signal": None,
            "volume_ratio_vs_20": round(volume_ratio, 4),
            "volume_diagnostics": volume_diagnostics,
            "message": "نسبت حجم کندل آخر به میانگین ۲۰ کندل قبلی بیش از ۲۰ برابر است؛ احتمال داده پرت وجود دارد و این تایم‌فریم از تأیید کنار گذاشته شد.",
            "data_quality_flags": ["extreme_volume_ratio"],
        }

    bullish_trend = last_close > ema20 > ema50
    score = 0
    reasons = []
    if bullish_trend:
        score += 40
        reasons.append("قیمت بالاتر از EMA20 و EMA20 بالاتر از EMA50 است.")
    elif last_close < ema20 < ema50:
        reasons.append("ساختار میانگین‌ها نزولی است.")
    else:
        reasons.append("روند میانگین‌ها هم‌جهت و صعودی نیست.")

    if rsi14 is not None and 50 <= rsi14 <= 70:
        score += 20
        reasons.append("RSI در محدوده مومنتوم مثبت و غیر افراطی است.")
    elif rsi14 is not None and rsi14 > 75:
        reasons.append("RSI بالاست؛ خطر ورود دیرهنگام وجود دارد.")
    elif rsi14 is not None and rsi14 < 40:
        reasons.append("مومنتوم ضعیف است.")

    if volume_ratio is not None and volume_ratio >= 1.2:
        score += 20
        reasons.append("حجم کندل آخر از میانگین ۲۰ کندل قبلی بیشتر است.")
    if change_pct > 0:
        score += 10
        reasons.append("آخرین کندل نسبت به کندل قبل مثبت بسته شده است.")
    if rsi14 is not None and rsi14 > 75:
        score = min(score, 50)

    setup = "watch_long" if bullish_trend and rsi14 is not None and 50 <= rsi14 <= 70 and score >= 60 else "no_setup"
    bearish_trend = last_close < ema20 < ema50
    bearish_score = 0
    bearish_reasons = []
    if bearish_trend:
        bearish_score += 40
        bearish_reasons.append("قیمت زیر EMA20 و EMA20 زیر EMA50 است؛ ساختار روند نزولی است.")
    if rsi14 is not None and 30 <= rsi14 <= 50:
        bearish_score += 20
        bearish_reasons.append("RSI در محدوده مومنتوم نزولی، بدون اشباع فروش شدید است.")
    if volume_ratio is not None and volume_ratio >= 1.2:
        bearish_score += 20
        bearish_reasons.append("حجم کندل آخر از میانگین ۲۰ کندل قبلی بیشتر است.")
    if change_pct < 0:
        bearish_score += 10
        bearish_reasons.append("آخرین کندل نسبت به کندل قبل منفی بسته شده است.")
    if rsi14 is not None and rsi14 < 25:
        bearish_score = min(bearish_score, 50)
        bearish_reasons.append("RSI بسیار پایین است؛ خطر ورود دیرهنگام به فروش وجود دارد.")
    bearish_setup = (
        "watch_short"
        if bearish_trend and rsi14 is not None and 30 <= rsi14 <= 50 and bearish_score >= 60
        else "no_setup"
    )
    short_stop = last_close + (1.5 * atr14) if atr14 is not None else None
    short_target = last_close - (3.0 * atr14) if atr14 is not None else None
    valid_short_price_order = (
        short_target is not None and short_stop is not None
        and isfinite(short_target) and isfinite(short_stop)
        and 0 < short_target < last_close < short_stop
    )
    if not valid_short_price_order:
        bearish_setup = "no_setup"
    try:
        entry_price = float(entry_price_override) if entry_price_override is not None else last_close
    except (TypeError, ValueError, OverflowError):
        return {
            "status": "invalid_data",
            "trade_signal": None,
            "data_quality_flags": ["invalid_entry_reference"],
            "message": "قیمت مرجع ورود عددی معتبر نیست؛ این تایم‌فریم از بررسی کنار گذاشته شد.",
        }
    if not isfinite(entry_price) or entry_price <= 0:
        return {
            "status": "invalid_data",
            "trade_signal": None,
            "data_quality_flags": ["invalid_entry_reference"],
            "message": "قیمت مرجع ورود باید مثبت و متناهی باشد؛ این تایم‌فریم از بررسی کنار گذاشته شد.",
        }
    stop = last_close - (1.5 * atr14) if atr14 is not None else None
    target = entry_price + (3.0 * atr14) if atr14 is not None else None
    valid_price_order = (
        stop is not None and target is not None
        and isfinite(stop) and isfinite(target)
        and 0 < stop < entry_price < target
    )
    if not calculate_position_size:
        long_setup = setup if valid_price_order else "no_setup"
        return {
            "status": "analyzed",
            "candle_count": len(candles),
            "latest_candle_time": times[-1],
            "latest_candle_open_time": times[-1],
            "last_close": last_close,
            "change_percent_last_candle": round(change_pct, 5),
            "ema20": round(ema20, 8),
            "ema50": round(ema50, 8),
            "rsi14": round(rsi14, 4) if rsi14 is not None else None,
            "atr14": round(atr14, 8) if atr14 is not None else None,
            "volume_ratio_vs_20": round(volume_ratio, 4) if volume_ratio is not None else None,
            "volume_diagnostics": volume_diagnostics,
            "technical_score": score,
            "setup": long_setup,
            "bearish_setup": bearish_setup,
            "bearish_technical_score": bearish_score,
            "bearish_reasons": bearish_reasons,
            "entry_reference": round(entry_price, 8) if long_setup == "watch_long" else None,
            "suggested_stop_reference": round(stop, 8) if long_setup == "watch_long" else None,
            "suggested_target_reference": round(target, 8) if long_setup == "watch_long" else None,
            "suggested_short_stop_reference": round(short_stop, 8) if bearish_setup == "watch_short" and short_stop is not None else None,
            "suggested_short_target_reference": round(short_target, 8) if bearish_setup == "watch_short" and short_target is not None else None,
            "position_sizing_status": "not_calculated",
            "position_sizing_skipped_reason": "market_scan_only",
            "reasons": reasons,
            "trade_signal": None,
            "message": "تحلیل تکنیکال بدون محاسبه اندازه موقعیت؛ اندازه موقعیت باید در موتور ریسکِ ارز مبنا محاسبه شود.",
        }
    if not valid_price_order:
        return {
            "status": "invalid_data",
            "trade_signal": None,
            "data_quality_flags": ["invalid_long_price_order"],
            "message": "ترتیب قیمت‌ها برای موقعیت خرید معتبر نیست؛ باید حد ضرر < ورود < حد سود باشد. این تایم‌فریم رد شد.",
        }
    valid_stop = True
    price_risk_per_unit = (entry_price - stop) if valid_stop else None
    fee_rate = max(0.0, float(fee_percent_per_side)) / 100.0
    slippage_rate = max(0.0, float(slippage_buffer_percent)) / 100.0
    # Fees apply on entry and exit. The round-trip slippage allowance is split
    # across both sides so it is not accidentally treated as a one-sided fee.
    estimated_fee_cost_per_unit = (
        (entry_price + stop) * fee_rate if valid_stop else None
    )
    estimated_slippage_cost_per_unit = (
        (entry_price + stop) * (slippage_rate / 2.0) if valid_stop else None
    )
    estimated_cost_per_unit = (
        estimated_fee_cost_per_unit + estimated_slippage_cost_per_unit
        if estimated_fee_cost_per_unit is not None
        and estimated_slippage_cost_per_unit is not None
        else None
    )
    total_risk_per_unit = (
        price_risk_per_unit + estimated_cost_per_unit
        if price_risk_per_unit is not None and estimated_cost_per_unit is not None
        else None
    )
    risk_budget_before_safety = (
        min(risk_budget_toman, max(0.0, available_risk_budget_toman))
        if available_risk_budget_toman is not None
        else risk_budget_toman
    )
    effective_risk_budget = risk_budget_before_safety * risk_safety_factor
    risk_limited_quantity = (
        effective_risk_budget / total_risk_per_unit
        if total_risk_per_unit is not None and total_risk_per_unit > 0 and effective_risk_budget > 0
        else None
    )
    cash_limited_quantity = (
        max(0.0, available_cash_toman) / entry_price
        if available_cash_toman is not None and entry_price > 0
        else None
    )
    exposure_limited_quantity = (
        max(0.0, max_position_value_toman) / entry_price
        if max_position_value_toman is not None and entry_price > 0
        else None
    )
    quantity_limits = [
        value for value in (risk_limited_quantity, cash_limited_quantity, exposure_limited_quantity)
        if value is not None
    ]
    quantity = min(quantity_limits) if quantity_limits and risk_limited_quantity is not None else None
    # Round down, then verify every cap against the unrounded calculations.
    # A tiny safety decrement handles binary-float boundary cases conservatively.
    if quantity is not None:
        quantity = max(0.0, int(quantity * 10_000_000_000) / 10_000_000_000)
        while quantity > 0:
            rounded_position_value = quantity * entry_price
            rounded_planned_loss = (
                quantity * total_risk_per_unit if total_risk_per_unit is not None else float("inf")
            )
            if (
                (available_cash_toman is None or rounded_position_value <= max(0.0, available_cash_toman))
                and (max_position_value_toman is None or rounded_position_value <= max(0.0, max_position_value_toman))
                and rounded_planned_loss <= effective_risk_budget
            ):
                break
            quantity = max(0.0, quantity - 0.0000000001)
    position_value = quantity * entry_price if quantity is not None else None
    price_loss = quantity * price_risk_per_unit if quantity is not None and price_risk_per_unit is not None else None
    cost_buffer = quantity * estimated_cost_per_unit if quantity is not None and estimated_cost_per_unit is not None else None
    planned_loss = quantity * total_risk_per_unit if quantity is not None and total_risk_per_unit is not None else None
    cash_limited = (
        quantity is not None and cash_limited_quantity is not None
        and cash_limited_quantity <= quantity + 1e-10
    )
    exposure_limited = (
        quantity is not None and exposure_limited_quantity is not None
        and exposure_limited_quantity <= quantity + 1e-10
    )

    return {
        "status": "analyzed",
        "candle_count": len(candles),
        "latest_candle_time": times[-1],
        "latest_candle_open_time": times[-1],
        "candle_timestamp_semantics": "UTC Unix timestamp marking candle open; latest_closed_candle_time is the close time",
        "last_close": last_close,
        "change_percent_last_candle": round(change_pct, 5),
        "ema20": round(ema20, 8),
        "ema50": round(ema50, 8),
        "rsi14": round(rsi14, 4) if rsi14 is not None else None,
        "atr14": round(atr14, 8) if atr14 is not None else None,
        "volume_ratio_vs_20": round(volume_ratio, 4) if volume_ratio is not None else None,
        "volume_diagnostics": volume_diagnostics,
        "technical_score": score,
        "setup": setup,
        "bearish_setup": bearish_setup,
        "bearish_technical_score": bearish_score,
        "bearish_reasons": bearish_reasons,
        "suggested_short_stop_reference": round(short_stop, 8) if bearish_setup == "watch_short" and short_stop is not None else None,
        "suggested_short_target_reference": round(short_target, 8) if bearish_setup == "watch_short" and short_target is not None else None,
        "entry_reference": round(entry_price, 8) if setup == "watch_long" else None,
        "entry_reference_source": "best_ask" if setup == "watch_long" and entry_price_override is not None else ("last_closed_candle" if setup == "watch_long" else None),
        "suggested_stop_reference": round(stop, 8) if setup == "watch_long" and stop is not None else None,
        "suggested_target_reference": round(target, 8) if setup == "watch_long" and target is not None else None,
        "risk_budget_toman": round(effective_risk_budget, 2),
        "risk_budget_before_safety_toman": round(risk_budget_before_safety, 2),
        "risk_safety_factor": round(risk_safety_factor, 4),
        "risk_safety_buffer_percent": round((1.0 - risk_safety_factor) * 100.0, 2),
        "available_cash_toman": round(available_cash_toman, 2) if available_cash_toman is not None else None,
        "max_position_value_toman": round(max_position_value_toman, 2) if max_position_value_toman is not None else None,
        "fee_percent_per_side": round(float(fee_percent_per_side), 5),
        "slippage_buffer_percent_round_trip": round(float(slippage_buffer_percent), 5),
        "risk_limited_quantity": round(risk_limited_quantity, 10) if setup == "watch_long" and risk_limited_quantity is not None else None,
        "cash_limited_quantity": round(cash_limited_quantity, 10) if setup == "watch_long" and cash_limited_quantity is not None else None,
        "exposure_limited_quantity": round(exposure_limited_quantity, 10) if setup == "watch_long" and exposure_limited_quantity is not None else None,
        "cash_limited": cash_limited if setup == "watch_long" else False,
        "exposure_limited": exposure_limited if setup == "watch_long" else False,
        "theoretical_quantity": round(quantity, 10) if setup == "watch_long" and quantity is not None else None,
        "theoretical_position_value_toman": round(position_value, 2) if setup == "watch_long" and position_value is not None else None,
        "theoretical_price_loss_toman": round(price_loss, 2) if setup == "watch_long" and price_loss is not None else None,
        "theoretical_cost_buffer_toman": round(cost_buffer, 2) if setup == "watch_long" and cost_buffer is not None else None,
        "estimated_fee_cost_per_unit": round(estimated_fee_cost_per_unit, 10) if setup == "watch_long" and estimated_fee_cost_per_unit is not None else None,
        "estimated_slippage_cost_per_unit": round(estimated_slippage_cost_per_unit, 10) if setup == "watch_long" and estimated_slippage_cost_per_unit is not None else None,
        "theoretical_planned_loss_toman": round(planned_loss, 2) if setup == "watch_long" and planned_loss is not None else None,
        "position_sizing_status": (
            "no_available_cash_or_risk_budget" if setup == "watch_long" and (quantity is None or quantity <= 0)
            else "exposure_limited" if setup == "watch_long" and exposure_limited
            else "cash_limited" if setup == "watch_long" and cash_limited
            else "risk_limited" if setup == "watch_long" and quantity is not None
            else "not_applicable"
        ),
        "reasons": reasons,
        "trade_signal": None,
        "message": "حجم نظری با بهترین قیمت فروش دفتر سفارش، سقف مواجهه سرمایه و برآورد کارمزد و لغزش محاسبه شده است؛ این مقادیر تضمین اجرای واقعی یا سقف زیان قطعی نیستند. هیچ سفارش واقعی ارسال نمی‌شود.",
    }



def check_entry_price_alignment(
    last_close: float,
    atr: float,
    best_ask: float,
    minimum_tolerance_percent: float = 0.75,
    maximum_tolerance_percent: float = 1.5,
    atr_tolerance_multiplier: float = 0.5,
) -> dict[str, Any]:
    """Reject candidate scoring when the live ask is too far from the latest candle close."""
    values = (last_close, atr, best_ask)
    if any(not isfinite(float(value)) or float(value) <= 0 for value in values):
        return {"is_aligned": False, "status": "invalid_price_reference"}
    deviation_percent = abs(float(best_ask) - float(last_close)) / float(last_close) * 100.0
    atr_percent = float(atr) / float(last_close) * 100.0
    tolerance_percent = min(
        maximum_tolerance_percent,
        max(minimum_tolerance_percent, atr_percent * atr_tolerance_multiplier),
    )
    return {
        "is_aligned": deviation_percent <= tolerance_percent,
        "status": "aligned" if deviation_percent <= tolerance_percent else "price_divergence",
        "last_close": round(float(last_close), 8),
        "best_ask": round(float(best_ask), 8),
        "deviation_percent": round(deviation_percent, 5),
        "atr_percent": round(atr_percent, 5),
        "allowed_deviation_percent": round(tolerance_percent, 5),
    }


def score_opportunity(
    five_min: dict[str, Any],
    fifteen_min: dict[str, Any],
    pressure: str | None,
    estimated_total_cost_percent: float,
    persistent_buy_pressure: bool = False,
) -> tuple[float | None, str, str]:
    """Score a two-timeframe candidate; weak volume or non-persistent buying cannot confirm it."""
    both_analyzed = five_min.get("status") == "analyzed" and fifteen_min.get("status") == "analyzed"
    if not both_analyzed:
        return None, "technical_data_unavailable", "داده تکنیکال ناکافی یا قدیمی؛ امتیاز معتبر صادر نشد"
    both_bullish = five_min.get("setup") == "watch_long" and fifteen_min.get("setup") == "watch_long"
    pressure_adjustment = 3 if pressure == "buy_side" else (-15 if pressure == "sell_side" else 0)
    persistence_bonus = 1 if pressure == "buy_side" and persistent_buy_pressure else 0
    cost_penalty = min(max(0.0, float(estimated_total_cost_percent or 0.0)) * 5, 10)
    raw_score = (int(five_min.get("technical_score") or 0) + int(fifteen_min.get("technical_score") or 0)) / 2
    score = round(max(0.0, min(100.0, raw_score + pressure_adjustment + persistence_bonus - cost_penalty)), 2)
    if both_bullish and pressure == "sell_side":
        return score, "orderbook_conflict_watch_only", "تأیید تکنیکال صعودی است اما فشار فروش دفتر سفارش مانع تأیید نهایی است"
    if both_bullish:
        volume_ratio_15m = fifteen_min.get("volume_ratio_vs_20")
        if not isinstance(volume_ratio_15m, (int, float)) or not isfinite(float(volume_ratio_15m)) or float(volume_ratio_15m) < 0.8:
            return score, "confirmation_pending_watch_only", "حجم ۱۵ دقیقه کمتر از ۸۰٪ میانگین ۲۰ کندل است؛ تأیید حجمی کافی نیست"
        # Order-book imbalance is a confirmation signal, not a mandatory entry gate.
        # An opposing sell-side book remains a hard veto above; balanced or non-persistent
        # buying is allowed to proceed to score, cost, fresh-book and risk checks.
        return score, "multi_timeframe_watch_long", "هم‌جهتی دو تایم‌فریم و حجم قابل قبول؛ فشار دفتر سفارش به‌عنوان تأیید کمکی لحاظ شد"
    if five_min.get("setup") == "watch_long" or fifteen_min.get("setup") == "watch_long":
        return score, "timeframe_conflict_watch_only", "ناهم‌جهتی تایم‌فریم‌ها؛ فقط زیرنظر"
    return score, "no_confirmed_setup", "شرایط ورود هم‌زمان تأیید نشد"


def score_directional_opportunity(
    five_min: dict[str, Any],
    fifteen_min: dict[str, Any],
    pressure: str | None,
    estimated_total_cost_percent: float,
    persistent_pressure: bool = False,
) -> tuple[float | None, str, str, str | None]:
    """Symmetric multi-timeframe BUY/SELL watch scoring; never submits an order."""
    if five_min.get("status") != "analyzed" or fifteen_min.get("status") != "analyzed":
        return None, "technical_data_unavailable", "داده دو تایم‌فریم برای تحلیل جهت کافی نیست.", None
    long_aligned = five_min.get("setup") == "watch_long" and fifteen_min.get("setup") == "watch_long"
    short_aligned = five_min.get("bearish_setup") == "watch_short" and fifteen_min.get("bearish_setup") == "watch_short"
    if long_aligned and short_aligned:
        return None, "directional_conflict_watch_only", "جهت‌های محاسبه‌شده متناقض‌اند؛ فقط زیرنظر.", None
    direction = "BUY" if long_aligned else ("SELL" if short_aligned else None)
    if direction is None:
        return None, "no_confirmed_directional_setup", "دو تایم‌فریم هم‌جهت نیستند؛ ورود تأیید نشد.", None
    expected_pressure = "buy_side" if direction == "BUY" else "sell_side"
    pressure_adjustment = 3 if pressure == expected_pressure else (-15 if pressure in ("buy_side", "sell_side") else 0)
    persistence_bonus = 1 if pressure == expected_pressure and persistent_pressure else 0
    cost_penalty = min(max(0.0, float(estimated_total_cost_percent or 0.0)) * 5, 10)
    if direction == "BUY":
        raw_score = (int(five_min.get("technical_score") or 0) + int(fifteen_min.get("technical_score") or 0)) / 2
    else:
        raw_score = (int(five_min.get("bearish_technical_score") or 0) + int(fifteen_min.get("bearish_technical_score") or 0)) / 2
    score = round(max(0.0, min(100.0, raw_score + pressure_adjustment + persistence_bonus - cost_penalty)), 2)
    # Keep an opposing live book as a veto, but do not require three repeated
    # snapshots when the book is balanced or the expected side is not persistent.
    if pressure in ("buy_side", "sell_side") and pressure != expected_pressure:
        return score, "confirmation_pending_watch_only", f"جهت {direction} از نظر تکنیکال هم‌راستاست اما فشار دفتر سفارش در جهت مخالف است.", direction
    if direction == "SELL":
        return score, "multi_timeframe_watch_short", "روند نزولی در دو تایم‌فریم؛ فشار فروش به امتیاز کمک می‌کند و نامزد ورود پس از کنترل ریسک است.", direction
    return score, "multi_timeframe_watch_long", "روند صعودی در دو تایم‌فریم؛ فشار خرید به امتیاز کمک می‌کند و نامزد ورود پس از کنترل ریسک است.", direction


def analyze_price_action_candles(
    candles: list[dict[str, Any]],
    expected_interval_seconds: int,
) -> dict[str, Any]:
    """Volume-independent trend analysis for decentralized FX price feeds."""
    if len(candles) < 55:
        return {"status": "insufficient_data", "setup": None, "bearish_setup": None}
    try:
        opens = [float(row["open"]) for row in candles]
        highs = [float(row["high"]) for row in candles]
        lows = [float(row["low"]) for row in candles]
        closes = [float(row["close"]) for row in candles]
        times = [int(row["time"]) for row in candles]
    except (KeyError, TypeError, ValueError, OverflowError):
        return {"status": "invalid_data", "setup": None, "bearish_setup": None}
    if expected_interval_seconds <= 0 or any(value <= 0 or not isfinite(value) for value in opens + highs + lows + closes):
        return {"status": "invalid_data", "setup": None, "bearish_setup": None}
    if any(high < max(open_price, close, low) or low > min(open_price, close, high)
           for open_price, high, low, close in zip(opens, highs, lows, closes)):
        return {"status": "invalid_data", "setup": None, "bearish_setup": None}
    if any(b <= a or b - a != expected_interval_seconds for a, b in zip(times, times[1:])):
        return {"status": "invalid_data", "setup": None, "bearish_setup": None}
    ema20 = _ema(closes[-100:], 20)
    ema50 = _ema(closes[-100:], 50)
    rsi14 = _rsi(closes, 14)
    true_ranges = [
        max(highs[index] - lows[index], abs(highs[index] - closes[index - 1]), abs(lows[index] - closes[index - 1]))
        for index in range(1, len(candles))
    ]
    atr14 = sum(true_ranges[-14:]) / min(14, len(true_ranges))
    if atr14 <= 0 or rsi14 is None:
        return {"status": "insufficient_data", "setup": None, "bearish_setup": None}
    last_close = closes[-1]
    change_pct = (last_close - closes[-2]) / closes[-2] * 100
    bullish = last_close > ema20 > ema50
    bearish = last_close < ema20 < ema50
    long_score = (40 if bullish else 0) + (20 if 50 <= rsi14 <= 70 else 0) + (10 if change_pct > 0 else 0)
    short_score = (40 if bearish else 0) + (20 if 30 <= rsi14 <= 50 else 0) + (10 if change_pct < 0 else 0)
    long_setup = "watch_long" if bullish and 50 <= rsi14 <= 70 and long_score >= 60 else "no_setup"
    short_setup = "watch_short" if bearish and 30 <= rsi14 <= 50 and short_score >= 60 else "no_setup"
    return {
        "status": "analyzed",
        "candle_count": len(candles),
        "latest_candle_time": times[-1],
        "last_close": last_close,
        "ema20": ema20,
        "ema50": ema50,
        "rsi14": rsi14,
        "atr14": atr14,
        "change_percent_last_candle": change_pct,
        "technical_score": long_score,
        "bearish_technical_score": short_score,
        "setup": long_setup,
        "bearish_setup": short_setup,
        "suggested_stop_reference": last_close - 1.5 * atr14 if long_setup == "watch_long" else None,
        "suggested_target_reference": last_close + 3.0 * atr14 if long_setup == "watch_long" else None,
        "suggested_short_stop_reference": last_close + 1.5 * atr14 if short_setup == "watch_short" else None,
        "suggested_short_target_reference": last_close - 3.0 * atr14 if short_setup == "watch_short" and last_close > 3.0 * atr14 else None,
        "volume_confirmation": "not_available_for_fx_spot",
    }


def score_price_action_opportunity(
    five_min: dict[str, Any],
    fifteen_min: dict[str, Any],
    spread_percent: float | None,
) -> tuple[float | None, str, str, str | None]:
    """FX direction confirmation without fabricating centralized volume or order-book data."""
    if five_min.get("status") != "analyzed" or fifteen_min.get("status") != "analyzed":
        return None, "technical_data_unavailable", "داده قیمت دو تایم‌فریم کافی نیست.", None
    if not isinstance(spread_percent, (int, float)) or not isfinite(float(spread_percent)) or spread_percent < 0:
        return None, "quote_spread_unavailable", "قیمت خرید/فروش برای محاسبه هزینه معامله در دسترس نیست.", None
    if float(spread_percent) > 0.08:
        return None, "spread_above_limit_watch_only", "اسپرد از سقف محافظه‌کارانه فارکس بیشتر است.", None
    long_aligned = five_min.get("setup") == "watch_long" and fifteen_min.get("setup") == "watch_long"
    short_aligned = five_min.get("bearish_setup") == "watch_short" and fifteen_min.get("bearish_setup") == "watch_short"
    if long_aligned == short_aligned:
        return None, "no_confirmed_directional_setup", "دو تایم‌فریم جهت واحد و معتبر ندارند.", None
    direction = "BUY" if long_aligned else "SELL"
    raw = (
        (float(five_min.get("technical_score") or 0) + float(fifteen_min.get("technical_score") or 0)) / 2
        if long_aligned else
        (float(five_min.get("bearish_technical_score") or 0) + float(fifteen_min.get("bearish_technical_score") or 0)) / 2
    )
    score = round(max(0.0, min(100.0, raw - min(float(spread_percent) * 5, 10))), 2)
    classification = "multi_timeframe_watch_long" if direction == "BUY" else "multi_timeframe_watch_short"
    return score, classification, f"سیگنال {direction} در دو تایم‌فریم؛ فقط پایش آزمایشی، بدون سفارش.", direction
