from app.exchanges.bybit import (
    BybitMarketDataError,
    eligible_linear_perpetuals,
    parse_closed_klines,
    parse_orderbook,
)


def test_universe_filters_active_usdt_linear_perpetuals_and_keeps_gold_tokens():
    instruments = {"list": [
        {"symbol": "BTCUSDT", "status": "Trading", "contractType": "LinearPerpetual", "quoteCoin": "USDT", "settleCoin": "USDT"},
        {"symbol": "ETHUSDT", "status": "Trading", "contractType": "LinearPerpetual", "quoteCoin": "USDT", "settleCoin": "USDT"},
        {"symbol": "BTCUSDC", "status": "Trading", "contractType": "LinearPerpetual", "quoteCoin": "USDC", "settleCoin": "USDC"},
        {"symbol": "OLDUSDT", "status": "Closed", "contractType": "LinearPerpetual", "quoteCoin": "USDT", "settleCoin": "USDT"},
        {"symbol": "XAUTUSDT", "status": "Trading", "contractType": "LinearPerpetual", "quoteCoin": "USDT", "settleCoin": "USDT"},
    ]}
    tickers = {"list": [
        {"symbol": "BTCUSDT", "turnover24h": "500", "lastPrice": "100", "markPrice": "100"},
        {"symbol": "ETHUSDT", "turnover24h": "200", "lastPrice": "10", "markPrice": "10"},
        {"symbol": "XAUTUSDT", "turnover24h": "1", "lastPrice": "2000", "markPrice": "2000"},
    ]}
    selected = eligible_linear_perpetuals(instruments, tickers, 1)
    assert selected == ["BTCUSDT", "XAUTUSDT"]


def test_orderbook_converts_bybit_bids_and_asks():
    book = parse_orderbook("BTCUSDT", {
        "b": [["100", "2"], ["99", "3"]],
        "a": [["101", "1"], ["102", "4"]],
    })
    assert book["exchange"] == "bybit"
    assert book["short_selling_supported"] is True
    assert book["bids"][0] == {"price": 100.0, "amount": 2.0}


def test_bybit_orderbook_sorts_full_depth_before_truncation():
    bids = [[str(price), "1"] for price in range(100, 125)]
    asks = [[str(price), "1"] for price in range(130, 105, -1)]
    book = parse_orderbook("BTCUSDT", {"b": bids, "a": asks})
    assert book["bids"][0]["price"] == 124.0
    assert book["asks"][0]["price"] == 106.0
    assert len(book["bids"]) == len(book["asks"]) == 20


def test_bybit_closed_candles_exclude_current_and_sort_oldest_first():
    result = {"list": [
        ["600000", "11", "13", "10", "12", "110", "1300"],
        ["300000", "10", "12", "9", "11", "100", "1100"],
    ]}
    candles = parse_closed_klines(result, 300, now_ms=800000)
    assert len(candles) == 1
    assert candles[0]["time"] == 300
    assert candles[0]["close"] == 11.0


def test_bybit_rejects_kline_gaps():
    result = {"list": [
        ["600000", "11", "13", "10", "12", "110", "1300"],
        ["0", "10", "12", "9", "11", "100", "1100"],
    ]}
    try:
        parse_closed_klines(result, 300, now_ms=1000000)
    except BybitMarketDataError:
        return
    raise AssertionError("Expected a kline gap to be rejected")
