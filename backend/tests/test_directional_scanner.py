from app.scanner import analyze_candles, score_directional_opportunity


def _bearish_but_not_oversold_candles(count=70):
    price = 200.0
    candles = []
    for index in range(count):
        phase = index % 14
        if phase < 6:
            change = 0.002
        else:
            change = -0.002
        open_price = price
        close = price * (1 + change)
        high = max(open_price, close) * 1.001
        low = min(open_price, close) * 0.999
        candles.append({
            "time": 1_800_000_000 + index * 300,
            "open": open_price,
            "high": high,
            "low": low,
            "close": close,
            "volume": 100.0,
        })
        price = close
    return candles


def test_analyze_candles_identifies_bearish_setup_and_short_risk_levels():
    result = analyze_candles(_bearish_but_not_oversold_candles(), expected_interval_seconds=300)
    assert result["status"] == "analyzed"
    assert result["bearish_setup"] == "watch_short"
    assert result["suggested_short_target_reference"] < result["last_close"]
    assert result["last_close"] < result["suggested_short_stop_reference"]
    assert result["setup"] != "watch_long"


def test_directional_scoring_does_not_require_persistent_sell_pressure():
    bearish = {
        "status": "analyzed",
        "setup": "no_setup",
        "technical_score": 0,
        "bearish_setup": "watch_short",
        "bearish_technical_score": 80,
        "volume_ratio_vs_20": 1.0,
    }
    score, classification, _, direction = score_directional_opportunity(
        bearish, bearish, "sell_side", 0.6, True
    )
    assert score >= 80
    assert classification == "multi_timeframe_watch_short"
    assert direction == "SELL"

    _, nonpersistent, _, nonpersistent_direction = score_directional_opportunity(
        bearish, bearish, "sell_side", 0.6, False
    )
    assert nonpersistent == "multi_timeframe_watch_short"
    assert nonpersistent_direction == "SELL"


def test_directional_scoring_confirms_buy_with_persistent_buy_pressure():
    bullish = {
        "status": "analyzed",
        "setup": "watch_long",
        "technical_score": 80,
        "bearish_setup": "no_setup",
        "bearish_technical_score": 0,
        "volume_ratio_vs_20": 1.0,
    }
    _, classification, _, direction = score_directional_opportunity(
        bullish, bullish, "buy_side", 0.6, True
    )
    assert classification == "multi_timeframe_watch_long"
    assert direction == "BUY"

    _, nonpersistent_classification, _, nonpersistent_direction = score_directional_opportunity(
        bullish, bullish, "buy_side", 0.6, False
    )
    assert nonpersistent_classification == "multi_timeframe_watch_long"
    assert nonpersistent_direction == "BUY"


def test_sell_pressure_requires_three_consecutive_observations():
    from app.main import _record_orderbook_pressure

    symbol = "BINANCE:TESTSELLPRESSURE"
    first = _record_orderbook_pressure(symbol, "sell_side", 1_800_300_000)
    second = _record_orderbook_pressure(symbol, "sell_side", 1_800_300_060)
    third = _record_orderbook_pressure(symbol, "sell_side", 1_800_300_120)
    assert first["persistent_sell_pressure"] is False
    assert second["persistent_sell_pressure"] is False
    assert third["persistent_sell_pressure"] is True
    assert third["consecutive_sell_scans"] == 3
