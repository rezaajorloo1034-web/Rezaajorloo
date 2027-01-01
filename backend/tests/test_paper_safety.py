from dataclasses import replace
from datetime import datetime, timezone

from fastapi.testclient import TestClient

import app.main as main


client = TestClient(main.app)


def _paper_post(path, **kwargs):
    headers = kwargs.pop("headers", {})
    headers["Authorization"] = "Bearer test-paper-token"
    return client.post(path, headers=headers, **kwargs)


def _isolated_paper_account(monkeypatch, cash=50_000_000.0):
    monkeypatch.setattr(main, "PAPER_API_TOKEN", "test-paper-token")
    # Unit tests emulate an initialized durable store; database writes are isolated.
    monkeypatch.setattr(main, "DATABASE_URL", "postgresql://unit-test")
    monkeypatch.setattr(main, "PAPER_STORAGE_MODE", "postgresql")
    monkeypatch.setattr(main, "_persist_paper_account", lambda: None)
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
    response = _paper_post("/paper/open", json={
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

    response = _paper_post("/paper/open", json={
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
    opened = _paper_post("/paper/open", json={
        "symbol": "XRPIRT",
        "entry": 1_000,
        "stop": 500,
        "target": 1_500,
    })
    assert opened.status_code == 200
    trade_id = opened.json()["trade"]["trade_id"]

    closed = _paper_post(f"/paper/close/{trade_id}", json={"exit_price": 1_000})
    assert closed.status_code == 200
    trade = closed.json()["trade"]
    assert trade["entry_fee_toman"] > 0
    assert trade["exit_fee_toman"] > 0
    assert trade["estimated_slippage_cost_toman"] > 0
    assert trade["realized_pnl_toman"] < 0
    assert trade["closed_at"]
    assert account["positions"] == {}


def test_paper_open_rejects_non_finite_prices(monkeypatch):
    _isolated_paper_account(monkeypatch)
    response = _paper_post("/paper/open", json={
        "symbol": "BTCIRT",
        "entry": "Infinity",
        "stop": 900,
        "target": 1_200,
    })
    assert response.status_code == 422


def test_paper_open_still_enforces_position_count_and_duplicate_symbol(monkeypatch):
    account = _isolated_paper_account(monkeypatch)
    first = _paper_post("/paper/open", json={
        "symbol": "BTCIRT", "entry": 1_000, "stop": 500, "target": 1_500
    })
    assert first.status_code == 200
    duplicate = _paper_post("/paper/open", json={
        "symbol": "BTCIRT", "entry": 1_000, "stop": 500, "target": 1_500
    })
    assert duplicate.status_code == 409

    for symbol in ("ETHIRT", "XRPIRT"):
        result = _paper_post("/paper/open", json={
            "symbol": symbol, "entry": 1_000, "stop": 500, "target": 1_500
        })
        assert result.status_code == 200
    fourth = _paper_post("/paper/open", json={
        "symbol": "ZECIRT", "entry": 1_000, "stop": 500, "target": 1_500
    })
    assert fourth.status_code == 400
    assert len(account["positions"]) == 3



def test_paper_mutations_fail_closed_without_configured_token(monkeypatch):
    _isolated_paper_account(monkeypatch)
    response_without_header = client.post("/paper/open", json={
        "symbol": "BTCIRT", "entry": 1_000, "stop": 900, "target": 1_200
    })
    assert response_without_header.status_code == 401

    monkeypatch.setattr(main, "PAPER_API_TOKEN", "")
    response_without_server_secret = client.post("/paper/open", json={
        "symbol": "BTCIRT", "entry": 1_000, "stop": 900, "target": 1_200
    })
    assert response_without_server_secret.status_code == 503

def test_paper_close_reports_net_pnl_consistent_with_cash_and_costs(monkeypatch):
    account = _isolated_paper_account(monkeypatch)
    opened = _paper_post("/paper/open", json={
        "symbol": "ADAIRT",
        "entry": 1_000,
        "stop": 500,
        "target": 1_500,
    })
    assert opened.status_code == 200
    trade_id = opened.json()["trade"]["trade_id"]
    cash_before_close = account["cash_toman"]

    closed = _paper_post(f"/paper/close/{trade_id}", json={"exit_price": 1_100})
    assert closed.status_code == 200
    trade = closed.json()["trade"]

    expected_net_pnl = (
        trade["proceeds_toman"]
        - trade["position_value_toman"]
        - trade["entry_fee_toman"]
        - trade["exit_fee_toman"]
        - trade["estimated_slippage_cost_toman"]
    )
    cash_change = account["cash_toman"] - cash_before_close
    assert trade["realized_pnl_toman"] == round(expected_net_pnl, 2)
    assert round(cash_change, 2) == round(
        trade["proceeds_toman"]
        - trade["exit_fee_toman"]
        - trade["estimated_slippage_cost_toman"],
        2,
    )
    assert "کارمزد ورود و خروج" in closed.json()["message"]
    assert account["positions"] == {}



def test_new_paper_account_starts_with_clean_performance_history():
    assert main.PAPER_ACCOUNT["starting_capital_toman"] == 50_000_000.0
    assert main.PAPER_ACCOUNT["cash_toman"] == 50_000_000.0
    assert main.PAPER_ACCOUNT["positions"] == {}
    assert main.PAPER_ACCOUNT["journal"] == []
    assert main.PAPER_ACCOUNT["next_trade_id"] == 1


def test_cumulative_open_risk_never_exceeds_account_limit(monkeypatch):
    account = _isolated_paper_account(monkeypatch)
    monkeypatch.setattr(
        main,
        "settings",
        replace(
            main.settings,
            max_open_risk_toman=250_000,
            max_risk_per_trade_toman=200_000,
        ),
    )

    for symbol in ("BTCIRT", "ETHIRT", "XRPIRT", "ADAIRT"):
        response = _paper_post("/paper/open", json={
            "symbol": symbol,
            "entry": 1_000,
            "stop": 500,
            "target": 1_500,
        })
        if response.status_code != 200:
            break
        total_open_risk = sum(
            float(position["planned_loss_toman"])
            for position in account["positions"].values()
        )
        assert total_open_risk <= 250_000.0

    assert len(account["positions"]) >= 2
    assert sum(
        float(position["planned_loss_toman"])
        for position in account["positions"].values()
    ) <= 250_000.0


def test_paper_open_fails_closed_without_durable_storage(monkeypatch):
    _isolated_paper_account(monkeypatch)
    monkeypatch.setattr(main, "DATABASE_URL", "")
    monkeypatch.setattr(main, "PAPER_STORAGE_MODE", "memory_fallback")

    response = _paper_post("/paper/open", json={
        "symbol": "BTCIRT",
        "entry": 1_000,
        "stop": 900,
        "target": 1_200,
    })

    assert response.status_code == 503
    assert "PostgreSQL پایدار" in response.json()["detail"]


def test_automatic_paper_entries_are_disabled_without_durable_storage(monkeypatch):
    monkeypatch.setattr(main, "DATABASE_URL", "")
    monkeypatch.setattr(main, "PAPER_STORAGE_MODE", "memory_fallback")

    status = main.paper_automation_status()

    assert status["automatic_market_scanning"] is True
    assert status["automatic_paper_entries"] is False
    assert status["paper_entry_block_reason"] == "durable_postgresql_storage_required"
    assert main._paper_storage_is_durable() is False


def test_paper_ledger_reconciliation_matches_open_and_closed_cash_flows(monkeypatch):
    _isolated_paper_account(monkeypatch)

    initial = main._paper_ledger_reconciliation()
    assert initial["is_consistent"] is True
    assert initial["difference_toman"] == 0

    opened = _paper_post("/paper/open", json={
        "symbol": "BTCIRT",
        "entry": 1_000,
        "stop": 900,
        "target": 1_200,
    })
    assert opened.status_code == 200
    after_open = main._paper_ledger_reconciliation()
    assert after_open["is_consistent"] is True
    assert after_open["open_entry_fees_toman"] > 0

    trade_id = opened.json()["trade"]["trade_id"]
    closed = _paper_post(f"/paper/close/{trade_id}", json={"exit_price": 1_100})
    assert closed.status_code == 200
    after_close = main._paper_ledger_reconciliation()
    assert after_close["is_consistent"] is True
    assert after_close["realized_pnl_toman"] == closed.json()["trade"]["realized_pnl_toman"]


def test_paper_ledger_reconciliation_flags_unexplained_cash_difference(monkeypatch):
    account = _isolated_paper_account(monkeypatch)
    account["cash_toman"] -= 1_000

    result = main._paper_ledger_reconciliation()

    assert result["is_consistent"] is False
    assert result["difference_toman"] == -1_000


def test_paper_open_rolls_back_memory_when_database_persist_fails(monkeypatch):
    account = _isolated_paper_account(monkeypatch)
    monkeypatch.setattr(
        main, "_persist_paper_account",
        lambda: (_ for _ in ()).throw(RuntimeError("simulated database outage")),
    )

    response = _paper_post("/paper/open", json={
        "symbol": "BTCIRT", "entry": 1_000, "stop": 900, "target": 1_200
    })

    assert response.status_code == 503
    assert account["cash_toman"] == 50_000_000.0
    assert account["positions"] == {}
    assert account["journal"] == []
    assert account["next_trade_id"] == 1


def test_paper_close_restores_open_position_when_database_persist_fails(monkeypatch):
    account = _isolated_paper_account(monkeypatch)
    opened = _paper_post("/paper/open", json={
        "symbol": "ETHIRT", "entry": 1_000, "stop": 900, "target": 1_200
    })
    assert opened.status_code == 200
    trade_id = opened.json()["trade"]["trade_id"]
    cash_before_close = account["cash_toman"]
    original_trade = dict(account["positions"][trade_id])

    monkeypatch.setattr(
        main, "_persist_paper_account",
        lambda: (_ for _ in ()).throw(RuntimeError("simulated database outage")),
    )
    response = _paper_post(f"/paper/close/{trade_id}", json={"exit_price": 1_050})

    assert response.status_code == 503
    assert account["cash_toman"] == cash_before_close
    assert account["positions"][trade_id] == original_trade
    assert account["journal"] == []



def test_daily_loss_and_existing_open_risk_share_one_combined_budget(monkeypatch):
    account = _isolated_paper_account(monkeypatch)
    monkeypatch.setattr(
        main,
        "settings",
        replace(
            main.settings,
            max_daily_loss_toman=600_000,
            max_open_risk_toman=600_000,
            max_risk_per_trade_toman=200_000,
        ),
    )

    first = _paper_post("/paper/open", json={
        "symbol": "BTCIRT",
        "entry": 1_000,
        "stop": 900,
        "target": 1_200,
    })
    assert first.status_code == 200
    existing_open_risk = sum(
        float(position["planned_loss_toman"])
        for position in account["positions"].values()
    )
    assert existing_open_risk > 0

    account["journal"].append({
        "trade_id": "loss-today",
        "status": "closed",
        "closed_at": datetime.now(timezone.utc).isoformat(),
        "realized_pnl_toman": -450_000,
    })

    # Realized losses plus the full planned loss of open positions consume
    # the same daily risk cap; the second entry must fail closed.
    rejected = _paper_post("/paper/open", json={
        "symbol": "ETHIRT",
        "entry": 1_000,
        "stop": 900,
        "target": 1_200,
    })

    assert rejected.status_code == 400
    assert set(account["positions"]) == {first.json()["trade"]["trade_id"]}
    assert main._paper_daily_realized_loss_toman() + main._paper_open_risk_toman() > 600_000
    assert rejected.json()["detail"]
