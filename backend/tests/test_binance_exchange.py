from app.exchanges.binance import eligible_usdt_spot_symbols, parse_closed_klines, parse_orderbook, ExchangeDataError


def test_eligible_symbols_are_active_spot_usdt_and_volume_ranked():
    info = {"symbols": [
        {"symbol": "BTCUSDT", "baseAsset": "BTC", "quoteAsset": "USDT", "status": "TRADING", "isSpotTradingAllowed": True},
        {"symbol": "ETHUSDT", "baseAsset": "ETH", "quoteAsset": "USDT", "status": "TRADING", "isSpotTradingAllowed": True},
        {"symbol": "BTCUPUSDT", "baseAsset": "BTCUP", "quoteAsset": "USDT", "status": "TRADING", "isSpotTradingAllowed": True},
        {"symbol": "OLDUSDT", "baseAsset": "OLD", "quoteAsset": "USDT", "status": "BREAK", "isSpotTradingAllowed": True},
        {"symbol": "BTCFDUSD", "baseAsset": "BTC", "quoteAsset": "FDUSD", "status": "TRADING", "isSpotTradingAllowed": True},
    ]}
    tickers = [
        {"symbol": "ETHUSDT", "quoteVolume": "200", "lastPrice": "2"},
        {"symbol": "BTCUSDT", "quoteVolume": "500", "lastPrice": "10"},
        {"symbol": "BTCUPUSDT", "quoteVolume": "999", "lastPrice": "1"},
    ]
    assert eligible_usdt_spot_symbols(info, tickers, 10) == ["BTCUSDT", "ETHUSDT"]


def test_parse_orderbook_normalizes_public_depth():
    book = parse_orderbook("BTCUSDT", {
        "lastUpdateId": 123,
        "bids": [["100", "2"], ["99", "3"]],
        "asks": [["101", "1"], ["102", "4"]],
    })
    assert book["exchange"] == "binance"
    assert book["bids"][0] == {"price": 100.0, "amount": 2.0}
    assert book["asks"][0]["price"] == 101.0


def test_orderbook_sorts_full_depth_before_selecting_best_levels():
    bids = [[str(price), "1"] for price in range(100, 125)]
    asks = [[str(price), "1"] for price in range(130, 105, -1)]
    book = parse_orderbook("BTCUSDT", {"bids": bids, "asks": asks})
    assert book["bids"][0]["price"] == 124.0
    assert book["asks"][0]["price"] == 106.0
    assert len(book["bids"]) == len(book["asks"]) == 20


def test_parse_closed_klines_excludes_open_candle_and_converts_milliseconds():
    rows = [
        [300000, "10", "12", "9", "11", "100", 599999],
        [600000, "11", "13", "10", "12", "110", 899999],
    ]
    candles = parse_closed_klines(rows, 300, now_ms=800000)
    assert len(candles) == 1
    assert candles[0]["time"] == 300
    assert candles[0]["close"] == 11.0


def test_parse_closed_klines_rejects_time_gaps():
    rows = [
        [0, "10", "12", "9", "11", "100", 299999],
        [600000, "11", "13", "10", "12", "110", 899999],
    ]
    try:
        parse_closed_klines(rows, 300, now_ms=1000000)
    except ExchangeDataError:
        return
    raise AssertionError("Expected a kline gap to be rejected")


def test_binance_scanner_route_is_read_only_and_spot_only():
    from app.main import app

    schema = app.openapi()
    route = schema["paths"]["/scan/binance/opportunities"]["get"]
    assert "Binance Spot" in route["description"]
    assert "limit" in {item["name"] for item in route["parameters"]}


def test_gold_backed_paxg_is_included_even_outside_top_volume_limit():
    info = {"symbols": [
        {"symbol": "BTCUSDT", "baseAsset": "BTC", "quoteAsset": "USDT", "status": "TRADING", "isSpotTradingAllowed": True},
        {"symbol": "PAXGUSDT", "baseAsset": "PAXG", "quoteAsset": "USDT", "status": "TRADING", "isSpotTradingAllowed": True},
    ]}
    tickers = [
        {"symbol": "BTCUSDT", "quoteVolume": "1000", "lastPrice": "100"},
        {"symbol": "PAXGUSDT", "quoteVolume": "1", "lastPrice": "2000"},
    ]
    assert eligible_usdt_spot_symbols(info, tickers, 1) == ["BTCUSDT", "PAXGUSDT"]
