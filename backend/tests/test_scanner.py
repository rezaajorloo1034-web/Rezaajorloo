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


def test_analyze_orderbook_handles_zero_total_volume():
    result = analyze_orderbook({
        "bids": [{"price": 99, "amount": 0}],
        "asks": [{"price": 101, "amount": 0}],
    })
    assert result["status"] == "observed"
    assert result["orderbook_imbalance"] is None
