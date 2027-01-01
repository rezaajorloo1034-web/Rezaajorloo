from app.exchanges.binance_futures import (
    BinanceFuturesError,
    eligible_usdt_perpetuals,
    parse_futures_orderbook,
    parse_mark_price,
)


def test_universe_only_includes_active_usdt_perpetuals_and_ranks_turnover():
    info = {"symbols": [
        {"symbol": "BTCUSDT", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT", "marginAsset": "USDT"},
        {"symbol": "ETHUSDT", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT", "marginAsset": "USDT"},
        {"symbol": "BTCUSDT_260327", "status": "TRADING", "contractType": "CURRENT_QUARTER", "quoteAsset": "USDT", "marginAsset": "USDT"},
        {"symbol": "BTCUSDC", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDC", "marginAsset": "USDC"},
    ]}
    tickers = [
        {"symbol": "ETHUSDT", "quoteVolume": "200", "lastPrice": "2"},
        {"symbol": "BTCUSDT", "quoteVolume": "500", "lastPrice": "10"},
    ]
    assert eligible_usdt_perpetuals(info, tickers, 10) == ["BTCUSDT", "ETHUSDT"]


def test_orderbook_marks_usdt_m_perpetual_and_supports_short():
    book = parse_futures_orderbook("BTCUSDT", {
        "lastUpdateId": 10, "bids": [["100", "2"]], "asks": [["101", "3"]]
    })
    assert book["market_type"] == "usdt_m_perpetual"
    assert book["short_selling_supported"] is True
    assert book["bids"][0]["price"] == 100.0


def test_mark_price_must_match_symbol_and_be_positive():
    assert parse_mark_price({"symbol": "BTCUSDT", "markPrice": "123.45"}, "BTCUSDT") == 123.45
    try:
        parse_mark_price({"symbol": "ETHUSDT", "markPrice": "123.45"}, "BTCUSDT")
    except BinanceFuturesError:
        return
    raise AssertionError("Expected mismatched mark-price symbol to be rejected")
