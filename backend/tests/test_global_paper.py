from app.global_paper import account_snapshot, close_position, mark_position, new_account, open_position


def test_long_position_opens_and_closes_with_positive_pnl():
    account = new_account(10_000)
    opened = open_position(account, symbol="BTCUSDT", market="binance_futures", side="LONG",
                           entry_price=100, stop_price=98, target_price=104, score=90)
    assert "trade" in opened
    trade = opened["trade"]
    assert trade["leverage"] == 1
    assert mark_position(account, trade["trade_id"], 105) == "take_profit"
    closed = close_position(account, trade["trade_id"], 105, "take_profit")
    assert closed["realized_pnl_usd"] > 0
    assert account_snapshot(account)["open_position_count"] == 0


def test_short_position_uses_inverse_stop_target_geometry_and_closes_profitably():
    account = new_account(10_000)
    opened = open_position(account, symbol="ETHUSDT", market="binance_futures", side="SHORT",
                           entry_price=100, stop_price=103, target_price=94, score=88)
    assert "trade" in opened
    trade = opened["trade"]
    assert mark_position(account, trade["trade_id"], 93) == "take_profit"
    closed = close_position(account, trade["trade_id"], 93, "take_profit")
    assert closed["realized_pnl_usd"] > 0


def test_short_stop_and_long_stop_are_directional():
    account = new_account()
    short = open_position(account, symbol="A", market="binance_futures", side="SHORT",
                          entry_price=100, stop_price=103, target_price=94, score=90)["trade"]
    assert mark_position(account, short["trade_id"], 104) == "stop_loss"
    assert close_position(account, short["trade_id"], 104, "stop_loss")["realized_pnl_usd"] < 0
    long = open_position(account, symbol="B", market="binance_futures", side="LONG",
                         entry_price=100, stop_price=97, target_price=106, score=90)["trade"]
    assert mark_position(account, long["trade_id"], 96) == "stop_loss"


def test_rejects_invalid_direction_geometry_and_duplicate_position():
    account = new_account()
    assert open_position(account, symbol="A", market="binance_futures", side="SHORT",
                         entry_price=100, stop_price=98, target_price=95, score=90)["rejected_reason"] == "invalid_short_stop_target_geometry"
    first = open_position(account, symbol="BTCUSDT", market="binance_futures", side="LONG",
                          entry_price=100, stop_price=98, target_price=104, score=90)
    assert "trade" in first
    assert open_position(account, symbol="BTCUSDT", market="binance_futures", side="SHORT",
                         entry_price=100, stop_price=103, target_price=94, score=90)["rejected_reason"] == "position_already_open"


def test_global_account_starts_with_virtual_usd_not_toman():
    account = new_account()
    snap = account_snapshot(account)
    assert snap["currency"] == "USD"
    assert snap["starting_capital_usd"] == 10_000
    assert snap["live_trading_enabled"] is False


def test_inverse_contract_uses_usd_contract_value_and_inverse_pnl():
    account = new_account(10_000)
    opened = open_position(
        account, symbol="PI_XBTUSD", market="kraken_futures", side="LONG",
        entry_price=50_000, stop_price=49_000, target_price=52_000, score=90,
        contract_type="inverse", contract_size=1.0, quote_currency="USD",
    )
    assert "trade" in opened
    trade = opened["trade"]
    assert trade["notional_usd"] <= 2_000.0
    assert trade["quantity"] == trade["notional_usd"]
    assert trade["planned_loss_usd"] <= 50.0 + 1e-8
    assert mark_position(account, trade["trade_id"], 52_500) == "take_profit"
    closed = close_position(account, trade["trade_id"], 52_500, "take_profit")
    assert closed["realized_pnl_usd"] > 0
    assert closed["contract_type"] == "inverse"


def test_inverse_short_loses_when_mark_rises_and_stop_is_triggered():
    account = new_account(10_000)
    opened = open_position(
        account, symbol="PI_ETHUSD", market="kraken_futures", side="SHORT",
        entry_price=2_500, stop_price=2_600, target_price=2_300, score=90,
        contract_type="inverse", contract_size=1.0, quote_currency="USD",
    )
    trade = opened["trade"]
    assert mark_position(account, trade["trade_id"], 2_650) == "stop_loss"
    closed = close_position(account, trade["trade_id"], 2_650, "stop_loss")
    assert closed["realized_pnl_usd"] < 0
