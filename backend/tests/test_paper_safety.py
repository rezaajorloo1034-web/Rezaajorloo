from copy import deepcopy
from datetime import datetime, timezone

from fastapi.testclient import TestClient

import app.main as main


client = TestClient(main.app)


def _isolated_paper_account(monkeypatch, cash=50_000_000.0):
    account = {
        "starting_capital_toman": 50_000_000.0,
        "cash_toman": cash,
        "positions": {},
        "journal": [],
        "next_trade_id": 1,
    }
    monkeypatch.setattr(main, "PAPER_ACCOUNT", account)
    return account


def test_paper_open_applies_safety_factor_exposure_and_estimated_costs(monkeypatch):
    account = _isolated_paper_account(monkeypatch)
    response = client.post("/paper/open", json={
        "symbol": "BTCIRT",
        "entry": 1_000,
        "stop": 500,
        "target": 1_500,
    })

    assert response.status_code == 200
    body = response.json()
    trade = body["trade"]
    assert body["live_trading_enabled"] is False
    assert trade["risk_budget_before_safety_toman"] == 200_000
    assert trade["risk_safety_factor"] == 0.90
    assert trade["planned_loss_toman"] <= 180_000
    assert trade["position_value_toman"] <= 12_500_000
    assert trade["entry_fee_toman"] > 0
    assert trade["slippage_buffer_percent_round_trip"] == 0.10
    assert account["cash_toman"] < 50_000_000


def test_paper_open_blocks_when_daily_loss_cap_is_exhausted(monkeypatch):
    account = _isolated_paper_account(monkeypatch)
    now = datetime.now(timezone.utc).isoformat()
    account["journal"].append({
        "trade_id": "loss-today",
        "status": "closed",
        "closed_at": now,
        "realized_pnl_toman": -600_000,
    })

    response = client.post("/paper/open", json={
        "symbol": "ETHIRT",
        "entry": 1_000,
        "stop": 900,
        "target": 1_200,
    })

    assert response.status_code == 400
    assert account["positions"] == {}
    assert account["cash_toman"] == 50_000_000


def test_daily_realized_loss_uses_only_current_utc_day_losses(monkeypatch):
    account = _isolated_paper_account(monkeypatch)
    today = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    account["journal"] = [
        {"closed_at": today.isoformat(), "realized_pnl_toman": -125_000},
        {"closed_at": today.isoformat(), "realized_pnl_toman": 75_000},
        {"closed_at": "2026-12-27T23:59:00+00:00", "realized_pnl_toman": -400_000},
        {"realized_pnl_toman": -900_000},
    ]

    assert main._paper_daily_realized_loss_toman(today) == 125_000


def test_paper_close_deducts_entry_exit_fees_and_slippage(monkeypatch):
    account = _isolated_paper_account(monkeypatch)
    opened = client.post("/paper/open", json={
        "symbol": "XRPIRT",
        "entry": 1_000,
        "stop": 500,
        "target": 1_500,
    })
    assert opened.status_code == 200
    trade_id = opened.json()["trade"]["trade_id"]

    closed = client.post(f"/paper/close/{trade_id}", json={"exit_price": 1_000})
    assert closed.status_code == 200
    trade = closed.json()["trade"]
    assert trade["entry_fee_toman"] > 0
    assert trade["exit_fee_toman"] > 0
    assert trade["estimated_slippage_cost_toman"] > 0
    assert trade["realized_pnl_toman"] < 0
    assert trade["closed_at"]
    assert account["positions"] == {}


def test_paper_open_rejects_non_finite_prices():
    response = client.post("/paper/open", json={
        "symbol": "BTCIRT",
        "entry": "Infinity",
        "stop": 900,
        "target": 1_200,
    })
    assert response.status_code == 422


def test_paper_open_still_enforces_position_count_and_duplicate_symbol(monkeypatch):
    account = _isolated_paper_account(monkeypatch)
    first = client.post("/paper/open", json={
        "symbol": "BTCIRT", "entry": 1_000, "stop": 500, "target": 1_500
    })
    assert first.status_code == 200
    duplicate = client.post("/paper/open", json={
        "symbol": "BTCIRT", "entry": 1_000, "stop": 500, "target": 1_500
    })
    assert duplicate.status_code == 409

    for symbol in ("ETHIRT", "XRPIRT"):
        result = client.post("/paper/open", json={
            "symbol": symbol, "entry": 1_000, "stop": 500, "target": 1_500
        })
        assert result.status_code == 200
    fourth = client.post("/paper/open", json={
        "symbol": "ZECIRT", "entry": 1_000, "stop": 500, "target": 1_500
    })
    assert fourth.status_code == 400
    assert len(account["positions"]) == 3
