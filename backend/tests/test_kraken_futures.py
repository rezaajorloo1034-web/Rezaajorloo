from app.exchanges.kraken_futures import (
    KrakenFuturesError,
    eligible_perpetuals,
    parse_closed_candles,
    parse_mark_price,
    parse_orderbook,
    parse_ticker,
)


def test_universe_filters_to_active_usd_perpetuals_and_ranks_volume():
    payload = {"result": "success", "tickers": [
        {"tag": "perpetual", "pair": "XBT:USD", "symbol": "PF_XBTUSD", "volumeQuote": 500, "bid": 100, "ask": 101, "markPrice": 100.5},
        {"tag": "perpetual", "pair": "ETH:USD", "symbol": "PF_ETHUSD", "volumeQuote": 200, "bid": 10, "ask": 11, "markPrice": 10.5},
        {"tag": "month", "pair": "XBT:USD", "symbol": "FF_XBTUSD", "volumeQuote": 900, "bid": 100, "ask": 101, "markPrice": 100.5},
        {"tag": "perpetual", "pair": "XBT:EUR", "symbol": "PF_XBTEUR", "volumeQuote": 999, "bid": 100, "ask": 101, "markPrice": 100.5},
    ]}
    assert eligible_perpetuals(payload, 10) == ["PF_XBTUSD", "PF_ETHUSD"]


def test_orderbook_normalizes_kraken_futures_depth():
    book = parse_orderbook("PF_XBTUSD", {
        "result": "success",
        "orderBook": {"bids": [[100, 2]], "asks": [[101, 3]]},
    })
    assert book["exchange"] == "kraken"
    assert book["short_selling_supported"] is True
    assert book["asks"][0]["price"] == 101.0


def test_orderbook_sorts_full_depth_before_selecting_best_levels():
    # Deliberately reverse the usual market ordering and put the best bid
    # beyond the first 20 raw rows, as observed in the live Kraken response.
    bids = [[float(price), 1] for price in range(100, 125)]
    asks = [[float(price), 1] for price in range(130, 105, -1)]
    book = parse_orderbook("PF_XBTUSD", {
        "orderBook": {"bids": bids, "asks": asks},
    })
    assert book["bids"][0]["price"] == 124.0
    assert book["asks"][0]["price"] == 106.0
    assert len(book["bids"]) == 20
    assert len(book["asks"]) == 20


def test_mark_price_must_match_symbol():
    assert parse_mark_price({"ticker": {"symbol": "PF_XBTUSD", "markPrice": 123}}, "PF_XBTUSD") == 123
    try:
        parse_mark_price({"ticker": {"symbol": "PF_ETHUSD", "markPrice": 123}}, "PF_XBTUSD")
    except KrakenFuturesError:
        return
    raise AssertionError("Expected symbol mismatch to be rejected")


def test_closed_candles_exclude_forming_and_convert_ms_timestamp():
    payload = {"candles": [
        {"time": 300000, "open": "10", "high": "12", "low": "9", "close": "11", "volume": 5},
        {"time": 600000, "open": "11", "high": "13", "low": "10", "close": "12", "volume": 6},
    ]}
    result = parse_closed_candles(payload, 300, now_ms=800000)
    assert len(result) == 1
    assert result[0]["time"] == 300
    assert result[0]["close"] == 11.0


def test_precious_metal_perpetuals_are_kept_in_watch_universe():
    payload = {"tickers": [
        {"tag": "perpetual", "pair": "XBT:USD", "symbol": "PF_XBTUSD", "volumeQuote": 900, "bid": 100, "ask": 101, "markPrice": 100.5},
        {"tag": "perpetual", "pair": "XAU:USD", "symbol": "PF_XAUUSD", "volumeQuote": 10, "bid": 2000, "ask": 2001, "markPrice": 2000.5},
        {"tag": "perpetual", "pair": "XAG:USD", "symbol": "PF_XAGUSD", "volumeQuote": 5, "bid": 20, "ask": 21, "markPrice": 20.5},
    ]}
    selected = eligible_perpetuals(payload, 1)
    assert "PF_XBTUSD" in selected
    assert "PF_XAUUSD" in selected
    assert "PF_XAGUSD" in selected


def test_inverse_perpetual_is_kept_and_identified_separately():
    payload = {"tickers": [
        {"tag": "perpetual", "pair": "XBT:USD", "symbol": "PI_XBTUSD", "volumeQuote": 800, "bid": 50000, "ask": 50001, "markPrice": 50000.5},
        {"tag": "perpetual", "pair": "XAU:USD", "symbol": "PF_XAUUSD", "volumeQuote": 100, "bid": 2000, "ask": 2001, "markPrice": 2000.5},
    ]}
    assert "PI_XBTUSD" in eligible_perpetuals(payload, 1)
    book = parse_orderbook("PI_XBTUSD", {
        "orderBook": {"bids": [[50000, 10]], "asks": [[50001, 10]]}
    })
    assert book["contract_type"] == "inverse"
    assert book["contract_size"] == 1.0


def test_parse_ticker_returns_matching_best_bid_ask_and_mark():
    parsed = parse_ticker({
        "result": "success",
        "ticker": {"symbol": "PF_XBTUSD", "bid": "40178", "ask": "40186", "markPrice": "40182"},
    }, "PF_XBTUSD")
    assert parsed == {"bid": 40178.0, "ask": 40186.0, "mark": 40182.0}


def test_parse_ticker_rejects_wrong_symbol_and_invalid_spread():
    for payload, symbol in (
        ({"ticker": {"symbol": "PF_ETHUSD", "bid": 1, "ask": 2, "markPrice": 1.5}}, "PF_XBTUSD"),
        ({"ticker": {"symbol": "PF_XBTUSD", "bid": 2, "ask": 1, "markPrice": 1.5}}, "PF_XBTUSD"),
    ):
        try:
            parse_ticker(payload, symbol)
        except KrakenFuturesError:
            continue
        raise AssertionError("Expected invalid ticker snapshot to be rejected")
