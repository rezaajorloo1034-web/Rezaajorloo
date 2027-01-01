from app.scanner import analyze_candles


def test_low_price_market_analysis_skips_toman_position_sizing():
    price = 0.0001
    candles = []
    for index in range(70):
        change = 0.002 if index % 14 < 6 else -0.002
        open_price = price
        close = price * (1 + change)
        candles.append({
            "time": 1_800_000_000 + index * 300,
            "open": open_price,
            "high": max(open_price, close) * 1.001,
            "low": min(open_price, close) * 0.999,
            "close": close,
            "volume": 100.0,
        })
        price = close

    result = analyze_candles(
        candles,
        expected_interval_seconds=300,
        calculate_position_size=False,
    )

    assert result["status"] == "analyzed"
    assert result["position_sizing_status"] == "not_calculated"
    assert result["position_sizing_skipped_reason"] == "market_scan_only"
    assert result["bearish_setup"] == "watch_short"
    assert "theoretical_quantity" not in result
