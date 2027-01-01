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


def test_analyze_orderbook_finds_best_prices_even_when_raw_levels_are_unsorted():
    # Put the actual best levels beyond the first ten raw entries.
    bids = [{"price": price, "amount": 1} for price in range(1, 26)]
    asks = [{"price": price, "amount": 1} for price in range(50, 25, -1)]
    result = analyze_orderbook({"symbol": "TEST", "bids": bids, "asks": asks})
    assert result["best_bid"] == 25
    assert result["best_ask"] == 26
    assert result["spread_percent"] < 4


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


def test_timeframe_snapshot_freshness_uses_separate_limits():
    from app.main import _timeframe_snapshot_freshness

    now = 1_800_000_000
    assert _timeframe_snapshot_freshness("5", now, now - 600)["is_fresh"] is True
    assert _timeframe_snapshot_freshness("5", now, now - 601)["is_fresh"] is False
    assert _timeframe_snapshot_freshness("15", now, now - 900)["is_fresh"] is True
    assert _timeframe_snapshot_freshness("15", now, now - 901)["is_fresh"] is False
    assert _timeframe_snapshot_freshness("5", now, now + 1)["is_fresh"] is False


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



def test_analyze_candles_rejects_long_setup_when_stop_is_not_below_entry():
    candles = _bullish_candles_for_sizing_test()
    result = analyze_candles(candles, entry_price_override=100.0)

    assert result["status"] == "invalid_data"
    assert result["trade_signal"] is None
    assert "invalid_long_price_order" in result["data_quality_flags"]
    assert "theoretical_quantity" not in result


def test_analyze_candles_rejects_non_finite_entry_reference():
    candles = _bullish_candles_for_sizing_test()
    result = analyze_candles(candles, entry_price_override=float("inf"))

    assert result["status"] == "invalid_data"
    assert result["trade_signal"] is None
    assert "invalid_entry_reference" in result["data_quality_flags"]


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



def test_analyze_candles_splits_round_trip_slippage_across_entry_and_exit():
    candles = _bullish_candles_for_sizing_test()
    result = analyze_candles(
        candles,
        risk_budget_toman=200_000,
        available_cash_toman=10_000_000,
        entry_price_override=125,
        fee_percent_per_side=0.2,
        slippage_buffer_percent=0.1,
    )

    assert result["setup"] == "watch_long"
    stop = result["suggested_stop_reference"]
    expected_fee_per_unit = (125 + stop) * 0.002
    expected_slippage_per_unit = (125 + stop) * 0.001 / 2
    assert abs(result["estimated_fee_cost_per_unit"] - expected_fee_per_unit) < 1e-8
    assert abs(result["estimated_slippage_cost_per_unit"] - expected_slippage_per_unit) < 1e-8
    assert result["theoretical_planned_loss_toman"] <= 200_000


def test_analyze_candles_never_exceeds_cash_exposure_or_risk_caps_after_rounding():
    candles = _bullish_candles_for_sizing_test()
    cash = 100_000.0
    exposure_cap = 25_000.0
    risk_cap = 50_000.0
    result = analyze_candles(
        candles,
        risk_budget_toman=200_000,
        available_cash_toman=cash,
        available_risk_budget_toman=risk_cap,
        entry_price_override=125,
        max_position_value_toman=exposure_cap,
        fee_percent_per_side=0.25,
        slippage_buffer_percent=0.1,
    )

    assert result["theoretical_position_value_toman"] <= exposure_cap
    assert result["theoretical_position_value_toman"] <= cash
    assert result["theoretical_planned_loss_toman"] <= risk_cap


def test_api_json_response_declares_utf8_charset_and_preserves_persian():
    from app.main import UTF8JSONResponse

    response = UTF8JSONResponse({"message": "متن فارسی"})
    assert response.headers["content-type"] == "application/json; charset=utf-8"
    assert "متن فارسی" in response.body.decode("utf-8")


def test_analyze_candles_rejects_duplicate_or_out_of_order_timestamps():
    candles = _bullish_candles_for_sizing_test()
    duplicate = [dict(candle) for candle in candles]
    duplicate[-1]["time"] = duplicate[-2]["time"]
    result_duplicate = analyze_candles(duplicate)
    assert result_duplicate["status"] == "invalid_data"
    assert "زمان کندل‌ها" in result_duplicate["message"]

    out_of_order = [dict(candle) for candle in candles]
    out_of_order[-1]["time"] = out_of_order[-2]["time"] - 300
    result_out_of_order = analyze_candles(out_of_order)
    assert result_out_of_order["status"] == "invalid_data"



def test_analyze_candles_rejects_inconsistent_ohlc():
    candles = _bullish_candles_for_sizing_test()
    candles[-1]["high"] = candles[-1]["close"] - 1
    result = analyze_candles(candles)
    assert result["status"] == "invalid_data"
    assert "OHLC" in result["message"]


def test_analyze_candles_rejects_gapped_or_misaligned_intervals():
    candles = _bullish_candles_for_sizing_test()
    aligned = [dict(candle, time=candle["time"] + 100) for candle in candles]
    result_ok = analyze_candles(aligned, expected_interval_seconds=300)
    assert result_ok["status"] == "analyzed"

    candles_with_gap = [dict(candle) for candle in aligned]
    candles_with_gap[-1]["time"] += 600
    result_gap = analyze_candles(candles_with_gap, expected_interval_seconds=300)
    assert result_gap["status"] == "invalid_data"
    assert "فاصله یا پرش زمانی" in result_gap["message"]

    candles_misaligned = [dict(candle) for candle in aligned]
    candles_misaligned[-1]["time"] += 1
    result_misaligned = analyze_candles(candles_misaligned, expected_interval_seconds=300)
    assert result_misaligned["status"] == "invalid_data"


def test_analyze_candles_applies_ten_percent_risk_safety_buffer():
    result = analyze_candles(
        _bullish_candles_for_sizing_test(),
        risk_budget_toman=200_000,
        available_cash_toman=10_000_000,
        available_risk_budget_toman=200_000,
        entry_price_override=125,
        fee_percent_per_side=0.25,
        slippage_buffer_percent=0.1,
        risk_safety_factor=0.90,
    )
    assert result["risk_budget_before_safety_toman"] == 200_000
    assert result["risk_budget_toman"] == 180_000
    assert result["risk_safety_buffer_percent"] == 10
    assert result["theoretical_planned_loss_toman"] <= 180_000


def test_sell_side_pressure_is_a_hard_veto_for_bullish_confirmation():
    from app.scanner import score_opportunity

    bullish = {"status": "analyzed", "setup": "watch_long", "technical_score": 90, "volume_ratio_vs_20": 1.0}
    score, classification, _ = score_opportunity(bullish, bullish, "sell_side", 0.6)
    assert score is not None
    assert classification == "orderbook_conflict_watch_only"
    assert classification != "multi_timeframe_watch_long"

    _, balanced_classification, _ = score_opportunity(
        bullish, bullish, "balanced", 0.6, persistent_buy_pressure=False
    )
    assert balanced_classification == "multi_timeframe_watch_long"

    _, nonpersistent_buy_classification, _ = score_opportunity(
        bullish, bullish, "buy_side", 0.6, persistent_buy_pressure=False
    )
    assert nonpersistent_buy_classification == "multi_timeframe_watch_long"

    # Three repeated book snapshots do not override weak 15m volume.
    weak_volume = {**bullish, "volume_ratio_vs_20": 0.79}
    strong_volume = {**bullish, "volume_ratio_vs_20": 1.0}
    _, weak_volume_classification, _ = score_opportunity(
        strong_volume, weak_volume, "buy_side", 0.6, persistent_buy_pressure=True
    )
    assert weak_volume_classification == "confirmation_pending_watch_only"

    _, persistent_classification, _ = score_opportunity(
        strong_volume, strong_volume, "buy_side", 0.6, persistent_buy_pressure=True
    )
    assert persistent_classification == "multi_timeframe_watch_long"


def test_directional_confirmation_does_not_require_three_persistent_book_scans():
    from app.scanner import score_directional_opportunity

    bullish = {
        "status": "analyzed", "setup": "watch_long", "technical_score": 85,
        "bearish_setup": None, "bearish_technical_score": 30,
    }
    bearish = {
        "status": "analyzed", "setup": None, "technical_score": 30,
        "bearish_setup": "watch_short", "bearish_technical_score": 85,
    }
    _, long_class, _, long_direction = score_directional_opportunity(
        bullish, bullish, "balanced", 0.3, persistent_pressure=False
    )
    assert long_class == "multi_timeframe_watch_long"
    assert long_direction == "BUY"

    _, short_class, _, short_direction = score_directional_opportunity(
        bearish, bearish, "balanced", 0.3, persistent_pressure=False
    )
    assert short_class == "multi_timeframe_watch_short"
    assert short_direction == "SELL"

    _, conflict_class, _, _ = score_directional_opportunity(
        bullish, bullish, "sell_side", 0.3, persistent_pressure=False
    )
    assert conflict_class == "confirmation_pending_watch_only"



def test_analyze_candles_rejects_extreme_volume_ratio_outlier():
    candles = _bullish_candles_for_sizing_test()
    for candle in candles[-21:-1]:
        candle["volume"] = 0.000001
    candles[-1]["volume"] = 100

    result = analyze_candles(candles)

    assert result["status"] == "insufficient_data"
    assert result["trade_signal"] is None
    assert "extreme_volume_ratio" in result["data_quality_flags"]


def test_entry_price_alignment_rejects_large_candle_to_ask_gap():
    from app.scanner import check_entry_price_alignment

    aligned = check_entry_price_alignment(1000, 10, 1006)
    divergent = check_entry_price_alignment(1000, 10, 1012)

    assert aligned["is_aligned"] is True
    assert divergent["is_aligned"] is False
    assert divergent["status"] == "price_divergence"
    assert divergent["deviation_percent"] == 1.2


def test_score_opportunity_rejects_unavailable_timeframe_data():
    from app.scanner import score_opportunity

    bullish = {"status": "analyzed", "setup": "watch_long", "technical_score": 90}
    unavailable = {"status": "unavailable", "setup": None, "technical_score": None}
    score, classification, _ = score_opportunity(bullish, unavailable, "buy_side", 0.6)
    assert score is None
    assert classification == "technical_data_unavailable"


def test_analyze_candles_rejects_zero_atr_flat_market_data():
    candles = _bullish_candles_for_sizing_test()
    for candle in candles:
        candle["open"] = 100
        candle["high"] = 100
        candle["low"] = 100
        candle["close"] = 100

    result = analyze_candles(candles)

    assert result["status"] == "insufficient_data"
    assert result["trade_signal"] is None
    assert "non_positive_atr" in result["data_quality_flags"]


def test_analyze_candles_rejects_zero_latest_or_baseline_volume():
    candles = _bullish_candles_for_sizing_test()
    candles[-1]["volume"] = 0

    latest_zero = analyze_candles(candles)
    assert latest_zero["status"] == "insufficient_data"
    assert latest_zero["trade_signal"] is None
    assert "zero_latest_or_baseline_volume" in latest_zero["data_quality_flags"]

    candles = _bullish_candles_for_sizing_test()
    for candle in candles[-21:-1]:
        candle["volume"] = 0

    baseline_zero = analyze_candles(candles)
    assert baseline_zero["status"] == "insufficient_data"
    assert baseline_zero["trade_signal"] is None
    assert "zero_latest_or_baseline_volume" in baseline_zero["data_quality_flags"]


def test_score_opportunity_never_confirms_zero_atr_or_zero_volume_data():
    from app.scanner import score_opportunity

    invalid_quality = {
        "status": "insufficient_data",
        "setup": None,
        "technical_score": None,
        "trade_signal": None,
    }
    healthy_bullish = {
        "status": "analyzed",
        "setup": "watch_long",
        "technical_score": 90,
    }

    score, classification, _ = score_opportunity(
        invalid_quality, healthy_bullish, "buy_side", 0.6
    )

    assert score is None
    assert classification == "technical_data_unavailable"



def test_orderbook_pressure_persistence_requires_three_consecutive_scans():
    from app.main import _record_orderbook_pressure

    symbol = "TESTPRESSUREPERSISTENCEIRT"
    first = _record_orderbook_pressure(symbol, "buy_side", 1_800_100_000)
    second = _record_orderbook_pressure(symbol, "buy_side", 1_800_100_060)
    third = _record_orderbook_pressure(symbol, "buy_side", 1_800_100_120)

    assert first["persistent_buy_pressure"] is False
    assert second["persistent_buy_pressure"] is False
    assert third["persistent_buy_pressure"] is True
    assert third["consecutive_buy_scans"] == 3

    sell = _record_orderbook_pressure(symbol, "sell_side", 1_800_100_180)
    assert sell["persistent_buy_pressure"] is False
    assert sell["consecutive_buy_scans"] == 0


def test_orderbook_pressure_history_does_not_count_duplicate_same_second():
    from app.main import _record_orderbook_pressure

    symbol = "TESTPRESSUREDUPLICATEIRT"
    first = _record_orderbook_pressure(symbol, "buy_side", 1_800_200_000)
    repeated = _record_orderbook_pressure(symbol, "buy_side", 1_800_200_000)

    assert first["sample_count"] == 1
    assert repeated["sample_count"] == 1
    assert repeated["consecutive_buy_scans"] == 1



def test_analyze_candles_reports_exact_zero_volume_cause_and_recent_activity():
    candles = _bullish_candles_for_sizing_test()
    candles[-1]["volume"] = 0

    latest_zero = analyze_candles(candles)
    assert latest_zero["status"] == "insufficient_data"
    assert "zero_latest_volume" in latest_zero["data_quality_flags"]
    assert "zero_baseline_volume" not in latest_zero["data_quality_flags"]
    assert latest_zero["volume_diagnostics"]["latest_candle_volume"] == 0
    assert latest_zero["volume_diagnostics"]["previous_20_nonzero_candle_count"] == 20
    assert latest_zero["volume_diagnostics"]["last_nonzero_candle_age"] == 1

    candles = _bullish_candles_for_sizing_test()
    for candle in candles[-21:-1]:
        candle["volume"] = 0

    baseline_zero = analyze_candles(candles)
    assert baseline_zero["status"] == "insufficient_data"
    assert "zero_baseline_volume" in baseline_zero["data_quality_flags"]
    assert "zero_latest_volume" not in baseline_zero["data_quality_flags"]
    assert baseline_zero["volume_diagnostics"]["previous_20_nonzero_candle_count"] == 0
    assert baseline_zero["volume_diagnostics"]["previous_20_zero_candle_count"] == 20
    assert baseline_zero["volume_diagnostics"]["last_nonzero_candle_age"] == 0

    candles = _bullish_candles_for_sizing_test()
    for candle in candles[-21:]:
        candle["volume"] = 0

    both_zero = analyze_candles(candles)
    assert "zero_latest_volume" in both_zero["data_quality_flags"]
    assert "zero_baseline_volume" in both_zero["data_quality_flags"]
    assert both_zero["volume_diagnostics"]["last_nonzero_candle_age"] == 21
