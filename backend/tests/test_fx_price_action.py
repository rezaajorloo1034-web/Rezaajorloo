from app.scanner import analyze_price_action_candles, score_price_action_opportunity


def _bearish_fx_candles(count=70):
    price = 1.20
    rows = []
    for index in range(count):
        change = 0.002 if index % 14 < 6 else -0.002
        open_price = price
        close = price * (1 + change)
        rows.append({
            "time": 1_800_000_000 + index * 300,
            "open": open_price,
            "high": max(open_price, close) * 1.001,
            "low": min(open_price, close) * 0.999,
            "close": close,
        })
        price = close
    return rows


def test_fx_price_action_analyzer_works_without_fake_volume():
    candles = _bearish_fx_candles()
    result = analyze_price_action_candles(candles, expected_interval_seconds=300)
    assert result["status"] == "analyzed"
    assert result["bearish_setup"] == "watch_short"
    assert result["volume_confirmation"] == "not_available_for_fx_spot"
    assert result["suggested_short_stop_reference"] > result["last_close"]
    assert result["suggested_short_target_reference"] < result["last_close"]


def test_fx_directional_score_requires_real_bid_ask_spread():
    bearish = {
        "status": "analyzed",
        "setup": "no_setup",
        "technical_score": 0,
        "bearish_setup": "watch_short",
        "bearish_technical_score": 70,
    }
    score, classification, _, direction = score_price_action_opportunity(
        bearish, bearish, 0.01
    )
    assert score > 0
    assert classification == "multi_timeframe_watch_short"
    assert direction == "SELL"

    _, missing, _, no_direction = score_price_action_opportunity(
        bearish, bearish, None
    )
    assert missing == "quote_spread_unavailable"
    assert no_direction is None

    _, wide, _, no_direction = score_price_action_opportunity(
        bearish, bearish, 0.10
    )
    assert wide == "spread_above_limit_watch_only"
    assert no_direction is None
