from app.scanner import analyze_orderbook


def test_analyze_orderbook_calculates_spread_volume_and_notional_pressure():
    result = analyze_orderbook({
        "exchange": "test",
        "symbol": "BTCIRT",
        "bids": [{"price": 99, "amount": 3}, {"price": 98, "amount": 1}],
        "asks": [{"price": 101, "amount": 1}, {"price": 102, "amount": 1}],
    })

    assert result["status"] == "observed"
    assert result["best_bid"] == 99
    assert result["best_ask"] == 101
    assert result["mid_price"] == 100
    assert result["spread_percent"] == 2
    assert result["spread_basis_points"] == 200
    assert result["bid_volume_top10"] == 4
    assert result["ask_volume_top10"] == 2
    assert result["orderbook_imbalance"] == round(1 / 3, 5)
    assert result["notional_imbalance"] > 0
    assert result["orderbook_pressure"] == "buy_side"
    assert result["trade_signal"] is None


def test_analyze_orderbook_rejects_missing_side():
    result = analyze_orderbook({"symbol": "BTCIRT", "bids": [], "asks": []})
    assert result["status"] == "insufficient_data"
    assert result["trade_signal"] is None


def test_analyze_orderbook_rejects_crossed_book():
    result = analyze_orderbook({
        "bids": [{"price": 102, "amount": 1}],
        "asks": [{"price": 101, "amount": 1}],
    })
    assert result["status"] == "crossed_or_invalid_book"
    assert result["trade_signal"] is None


def test_analyze_orderbook_rejects_zero_volume_levels():
    result = analyze_orderbook({
        "bids": [{"price": 99, "amount": 0}],
        "asks": [{"price": 101, "amount": 0}],
    })
    # The scanner requires positive displayed amounts; zero-depth books are invalid.
    assert result["status"] == "invalid_data"
    assert result["trade_signal"] is None


from app.scanner import analyze_candles


def test_analyze_candles_requires_enough_history():
    result = analyze_candles([{"time": i, "open": 10, "high": 11, "low": 9, "close": 10, "volume": 1} for i in range(20)])
    assert result["status"] == "insufficient_history"
    assert result["trade_signal"] is None


def test_analyze_candles_returns_indicators_without_live_signal():
    candles = []
    for i in range(80):
        close = 100 + i * 0.2 + (2 if i % 4 in (2, 3) else 0)
        candles.append({
            "time": 1_700_000_000 + i * 3600,
            "open": close - 0.1,
            "high": close + 1,
            "low": close - 1,
            "close": close,
            "volume": 100 + (20 if i == 79 else 0),
        })
    result = analyze_candles(candles)
    assert result["status"] == "analyzed"
    assert result["ema20"] > 0
    assert result["ema50"] > 0
    assert result["rsi14"] is not None
    assert result["atr14"] > 0
    assert result["trade_signal"] is None



def _bullish_candles_for_sizing_test():
    candles = []
    for i in range(80):
        close = 100 + i * 0.2 + (2 if i % 4 in (2, 3) else 0)
        candles.append({
            "time": 1_700_000_000 + i * 300,
            "open": close - 0.1,
            "high": close + 1,
            "low": close - 1,
            "close": close,
            "volume": 100 + (20 if i == 79 else 0),
        })
    return candles


def test_analyze_candles_caps_position_value_by_available_paper_cash():
    result = analyze_candles(
        _bullish_candles_for_sizing_test(),
        risk_budget_toman=200_000,
        available_cash_toman=1_000,
        available_risk_budget_toman=150_000,
    )

    assert result["setup"] == "watch_long"
    assert result["position_sizing_status"] == "cash_limited"
    assert result["cash_limited"] is True
    assert result["theoretical_position_value_toman"] <= 1_000
    assert result["theoretical_planned_loss_toman"] <= 150_000


def test_analyze_candles_caps_planned_loss_by_remaining_open_risk():
    result = analyze_candles(
        _bullish_candles_for_sizing_test(),
        risk_budget_toman=200_000,
        available_cash_toman=1_000_000_000,
        available_risk_budget_toman=50_000,
    )

    assert result["setup"] == "watch_long"
    assert result["risk_budget_toman"] == 50_000
    assert result["position_sizing_status"] == "risk_limited"
    assert result["theoretical_planned_loss_toman"] <= 50_000
    assert result["theoretical_position_value_toman"] <= 1_000_000_000



def test_analyze_candles_caps_exposure_at_configured_fraction_of_cash():
    result = analyze_candles(
        _bullish_candles_for_sizing_test(),
        risk_budget_toman=200_000,
        available_cash_toman=100_000,
        available_risk_budget_toman=200_000,
        entry_price_override=125,
        max_position_value_toman=25_000,
        fee_percent_per_side=0.2,
        slippage_buffer_percent=0.1,
    )

    assert result["setup"] == "watch_long"
    assert result["entry_reference"] == 125
    assert result["entry_reference_source"] == "best_ask"
    assert result["exposure_limited"] is True
    assert result["position_sizing_status"] == "exposure_limited"
    assert result["theoretical_position_value_toman"] <= 25_000


def test_analyze_candles_includes_round_trip_costs_in_planned_risk():
    candles = _bullish_candles_for_sizing_test()
    result_with_costs = analyze_candles(
        candles,
        risk_budget_toman=200_000,
        available_cash_toman=10_000_000,
        entry_price_override=125,
        fee_percent_per_side=0.2,
        slippage_buffer_percent=0.1,
    )
    result_without_costs = analyze_candles(
        candles,
        risk_budget_toman=200_000,
        available_cash_toman=10_000_000,
        entry_price_override=125,
        fee_percent_per_side=0,
        slippage_buffer_percent=0,
    )

    assert result_with_costs["theoretical_planned_loss_toman"] <= 200_000
    assert abs(
        result_with_costs["theoretical_planned_loss_toman"]
        - result_with_costs["theoretical_price_loss_toman"]
        - result_with_costs["theoretical_cost_buffer_toman"]
    ) <= 0.02
    assert result_with_costs["theoretical_quantity"] < result_without_costs["theoretical_quantity"]
