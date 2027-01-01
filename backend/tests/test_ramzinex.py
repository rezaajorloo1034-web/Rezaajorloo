import asyncio

from app.exchanges import ramzinex


def test_data_unwraps_common_response_shapes():
    assert ramzinex._data({"status": 0, "data": {"pairs": [1]}}) == {"pairs": [1]}
    assert ramzinex._data({"status": "ok", "data": {"data": {"pairs": [2]}}}) == {"pairs": [2]}


def test_data_rejects_error_status():
    try:
        ramzinex._data({"status": 1, "data": {}})
    except ramzinex.ExchangeDataError:
        pass
    else:
        raise AssertionError("Expected ExchangeDataError")


def test_get_orderbook_normalizes_buy_and_sell_levels(monkeypatch):
    async def fake_get(path):
        assert path.endswith("/orderbooks/42/buys_sells")
        return {
            "status": 0,
            "data": {
                "buys": [{"price": "10", "volume": "2"}, ["9", "3"], "bad"],
                "sells": [{"price": "11", "amount": "4"}],
            },
        }

    monkeypatch.setattr(ramzinex, "_get", fake_get)
    book = asyncio.run(ramzinex.get_orderbook(42))

    assert book["pair_id"] == 42
    assert book["bids"] == [{"price": 10.0, "amount": 2.0}, {"price": 9.0, "amount": 3.0}]
    assert book["asks"] == [{"price": 11.0, "amount": 4.0}]
    assert book["verification"].startswith("provisional")


def test_get_orderbook_sorts_full_depth_before_truncation(monkeypatch):
    async def fake_get(path):
        return {"status": 0, "data": {
            "buys": [{"price": str(p), "amount": "1"} for p in range(100, 125)],
            "sells": [{"price": str(p), "amount": "1"} for p in range(130, 105, -1)],
        }}
    monkeypatch.setattr(ramzinex, "_get", fake_get)
    book = asyncio.run(ramzinex.get_orderbook(42))
    assert book["bids"][0]["price"] == 124.0
    assert book["asks"][0]["price"] == 106.0
    assert len(book["bids"]) == len(book["asks"]) == 20


def test_get_orderbook_rejects_non_positive_pair_id():
    try:
        asyncio.run(ramzinex.get_orderbook(0))
    except ValueError:
        pass
    else:
        raise AssertionError("Expected ValueError")
