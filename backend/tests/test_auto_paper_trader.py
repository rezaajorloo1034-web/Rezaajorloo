import asyncio
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

import app.main as main


def _candidate(score=85.0):
    return {
        "symbol": "TESTIRT",
        "best_ask": 1001.0,
        "classification": "multi_timeframe_watch_long",
        "opportunity_score": score,
        "estimated_total_cost_percent": 0.8,
        "orderbook_pressure": "buy_side",
        "pressure_persistence": {
            "persistent_buy_pressure": True,
            "consecutive_buy_scans": 3,
        },
        "timeframe_alignment_status": "within_15m_skew_limit",
        "entry_price_alignment_status": "aligned",
        "technical_analysis": {
            "5m": {
                "status": "analyzed",
                "setup": "watch_long",
                "suggested_stop_reference": 950.0,
                "suggested_target_reference": 1100.0,
            },
            "15m": {
                "status": "analyzed",
                "setup": "watch_long",
                "volume_ratio_vs_20": 1.1,
                "suggested_stop_reference": 940.0,
                "suggested_target_reference": 1200.0,
            },
        },
    }


def _isolated_account(monkeypatch):
    account = {
        "starting_capital_toman": 50_000_000.0,
        "cash_toman": 50_000_000.0,
        "positions": {},
        "journal": [],
        "next_trade_id": 1,
    }
    monkeypatch.setattr(main, "PAPER_ACCOUNT", account)
    monkeypatch.setattr(main, "DATABASE_URL", "postgresql://unit-test")
    monkeypatch.setattr(main, "PAPER_STORAGE_MODE", "postgresql")
    monkeypatch.setattr(main, "_persist_paper_account", lambda: None)
    return account


def test_auto_paper_entry_requires_strict_confirmation(monkeypatch):
    account = _isolated_account(monkeypatch)

    async def should_not_fetch(_symbol):
        raise AssertionError("unqualified candidates must not reach the exchange recheck")

    monkeypatch.setattr(main, "get_nobitex_orderbook", should_not_fetch)
    candidate = _candidate(score=79.99)

    result = asyncio.run(main._auto_open_paper_candidate_async(candidate))

    assert result["rejected_reason"] == "opportunity_score_below_minimum"
    assert account["positions"] == {}


def test_auto_paper_entry_does_not_require_persistent_orderbook_pressure(monkeypatch):
    _isolated_account(monkeypatch)
    monkeypatch.setattr(main, "_paper_storage_is_durable", lambda: True)
    candidate = _candidate()
    candidate["orderbook_pressure"] = "balanced"
    candidate["pressure_persistence"] = {
        "persistent_buy_pressure": False,
        "consecutive_buy_scans": 0,
    }

    assert main._paper_candidate_entry_block_reason(candidate) is None


def test_auto_paper_entry_rechecks_market_and_applies_risk_limits(monkeypatch):
    account = _isolated_account(monkeypatch)

    async def fresh_book(_symbol):
        return {
            "exchange": "nobitex",
            "symbol": "TESTIRT",
            "bids": [{"price": 999.0, "amount": 30_000.0}],
            "asks": [{"price": 1001.0, "amount": 30_000.0}],
        }

    monkeypatch.setattr(main, "get_nobitex_orderbook", fresh_book)
    result = asyncio.run(main._auto_open_paper_candidate_async(_candidate()))

    assert result is not None
    assert result["live_trading_enabled"] is False
    trade = result["trade"]
    assert trade["symbol"] == "TESTIRT"
    assert trade["entry"] == 1001.0
    assert trade["stop"] == 950.0
    assert trade["target"] == 1100.0
    assert trade["planned_loss_toman"] <= 180_000.0
    assert trade["position_value_toman"] <= 12_500_000.0
    assert len(account["positions"]) == 1


def test_auto_paper_entry_blocks_recent_stop_loss_reentry(monkeypatch):
    account = _isolated_account(monkeypatch)
    account["journal"].append({
        "symbol": "TESTIRT",
        "status": "closed",
        "exit_reason": "stop_loss",
        "closed_at": main.datetime.now(main.timezone.utc).isoformat(),
    })

    async def should_not_fetch(_symbol):
        raise AssertionError("cooldown candidates must not reach the exchange recheck")

    monkeypatch.setattr(main, "get_nobitex_orderbook", should_not_fetch)
    result = asyncio.run(main._auto_open_paper_candidate_async(_candidate()))

    assert result["rejected_reason"] == "symbol_stop_loss_cooldown"
    assert account["positions"] == {}
    assert main._paper_symbol_cooldown_remaining_seconds("TESTIRT") > 0


def test_paper_symbol_cooldown_expires_and_does_not_apply_after_take_profit(monkeypatch):
    account = _isolated_account(monkeypatch)
    closed_at = main.datetime.now(main.timezone.utc) - timedelta(seconds=main.PAPER_AUTO_STOP_LOSS_COOLDOWN_SECONDS + 5)
    account["journal"].append({
        "symbol": "TESTIRT", "exit_reason": "stop_loss", "closed_at": closed_at.isoformat(),
    })
    assert main._paper_symbol_cooldown_remaining_seconds("TESTIRT") == 0
    account["journal"][-1]["exit_reason"] = "take_profit"
    assert main._paper_symbol_cooldown_remaining_seconds("TESTIRT") == 0


def test_auto_paper_entry_rejects_stale_or_thin_recheck(monkeypatch):
    account = _isolated_account(monkeypatch)

    async def thin_book(_symbol):
        return {
            "exchange": "nobitex",
            "symbol": "TESTIRT",
            "bids": [{"price": 999.0, "amount": 100.0}],
            "asks": [{"price": 1001.0, "amount": 100.0}],
        }

    monkeypatch.setattr(main, "get_nobitex_orderbook", thin_book)
    result = asyncio.run(main._auto_open_paper_candidate_async(_candidate()))

    assert result["rejected_reason"] == "fresh_orderbook_depth_below_minimum"
    assert account["positions"] == {}


def test_automatic_scan_status_exposes_paper_only_policy(monkeypatch):
    monkeypatch.setattr(main, "DATABASE_URL", "postgresql://unit-test")
    monkeypatch.setattr(main, "PAPER_STORAGE_MODE", "postgresql")
    response = main.paper_automation_status()

    assert response["automatic_market_scanning"] is True
    assert response["automatic_paper_entries"] is True
    assert response["mode"] == "paper"
    assert response["live_trading_enabled"] is False
    assert response["entry_policy"]["required_consecutive_buy_scans"] == 0


def test_paper_dashboard_combines_live_status_and_account(monkeypatch):
    account = _isolated_account(monkeypatch)
    account["positions"]["1"] = {
        "trade_id": "1", "symbol": "TESTIRT", "status": "open",
        "position_value_toman": 1_000_000.0, "planned_loss_toman": 10_000.0,
    }

    async def usd_context():
        return {"status": "ok", "trend": "sideways"}

    monkeypatch.setattr(main, "get_usd_market_context", usd_context)
    result = asyncio.run(main.paper_dashboard())

    assert result["mode"] == "paper"
    assert result["account"]["open_position_count"] == 1
    assert result["account"]["positions"][0]["symbol"] == "TESTIRT"
    assert result["automation"]["live_trading_enabled"] is False
    assert result["monitor"]["open_position_count"] == 1
    assert result["live_trading_enabled"] is False
    assert result["notification_delivery"]["provider"] == "telegram"
    assert result["notification_delivery"]["configured"] is False


def test_telegram_notification_status_never_exposes_secrets(monkeypatch):
    monkeypatch.setattr(main, "TELEGRAM_BOT_TOKEN", "secret-token")
    monkeypatch.setattr(main, "TELEGRAM_CHAT_ID", "123456")
    result = main.paper_notifications_status()
    assert result["configured"] is True
    assert result["provider"] == "telegram"
    assert "secret-token" not in str(result)
    assert "123456" not in str(result)


def test_telegram_alert_is_safely_disabled_without_configuration(monkeypatch):
    monkeypatch.setattr(main, "TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setattr(main, "TELEGRAM_CHAT_ID", "")
    assert asyncio.run(main._send_telegram_alert("test")) is False


def test_automatic_scan_covers_irt_and_usdt_but_only_irt_can_auto_enter(monkeypatch):
    calls = []
    scan_parameters = []

    def report(quote):
        return {
            "results": [{
                "symbol": "SAMPLE" + quote,
                "opportunity_score": 75.0,
                "classification": "watch_only",
                "pressure_persistence": {},
            }],
            "available_market_count": 100,
            "observed_market_count": 80,
            "orderbook_candidate_count": 10,
            "technical_analysis_count": 5,
            "confirmed_multi_timeframe_watch_count": 1,
            "technical_classification_counts": {"watch_only": 1},
            "usdt_market_context": {"trend_24h": "rising"},
        }

    async def fake_scan(**kwargs):
        calls.append(kwargs["quote"])
        scan_parameters.append((kwargs["limit"], kwargs["candle_limit"]))
        return report(kwargs["quote"])

    async def no_entry(_item):
        return {"rejected_reason": "test_no_entry"}

    async def usd_context():
        return {"trend": "sideways"}

    async def no_alert(_message):
        return False

    monkeypatch.setattr(main, "scan_nobitex_opportunities", fake_scan)
    monkeypatch.setattr(main, "_paper_storage_is_durable", lambda: True)
    monkeypatch.setattr(main, "_auto_open_paper_candidate_async", no_entry)
    monkeypatch.setattr(main, "get_usd_market_context", usd_context)
    monkeypatch.setattr(main, "_send_telegram_alert", no_alert)
    monkeypatch.setattr(main, "PAPER_AUTO_SCAN_STATE", {
        "scan_count": 0,
        "last_error": None,
        "last_top_candidates": [],
    })

    asyncio.run(main._automatic_scan_cycle())

    assert calls == ["IRT", "USDT"]
    assert scan_parameters == [(40, 40), (40, 40)]
    summary = main.PAPER_AUTO_SCAN_STATE["last_scan_summary"]
    assert set(summary["markets_scanned_by_quote"]) == {"IRT", "USDT"}
    assert summary["markets_scanned_by_quote"]["IRT"]["automatic_paper_entries_enabled"] is True
    assert summary["markets_scanned_by_quote"]["USDT"]["automatic_paper_entries_enabled"] is True
    assert {item["market_quote"] for item in main.PAPER_AUTO_SCAN_STATE["last_top_candidates"]} == {"IRT", "USDT"}


def test_scan_worker_survives_transient_cycle_failure(monkeypatch):
    attempts = []
    recovered = asyncio.Event()

    async def flaky_cycle():
        attempts.append(len(attempts) + 1)
        if len(attempts) == 1:
            raise RuntimeError("temporary exchange failure")
        main.PAPER_AUTO_SCAN_STATE["last_error"] = None
        recovered.set()

    async def no_alert(_message):
        return False

    monkeypatch.setattr(main, "_automatic_scan_cycle", flaky_cycle)
    monkeypatch.setattr(main, "_send_telegram_alert", no_alert)
    monkeypatch.setattr(main, "PAPER_AUTO_SCAN_INTERVAL_SECONDS", 0)

    async def run_worker():
        task = asyncio.create_task(main._paper_auto_scan_loop())
        try:
            await asyncio.wait_for(recovered.wait(), timeout=1)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(run_worker())
    assert attempts[:2] == [1, 2]



def test_fx_entry_snapshot_rejects_stale_candles():
    now = 1_800_000_000
    fresh = {
        "latest_5m_close_time": now - 300,
        "latest_15m_close_time": now - 900,
    }
    assert main._fx_entry_snapshot_block_reason(fresh, now) is None
    stale_5m = {**fresh, "latest_5m_close_time": now - 601}
    assert main._fx_entry_snapshot_block_reason(stale_5m, now) == "fx_technical_snapshot_stale"
    future = {**fresh, "latest_15m_close_time": now + 1}
    assert main._fx_entry_snapshot_block_reason(future, now) == "fx_technical_snapshot_stale"


def test_auto_paper_entry_returns_exact_safe_ledger_rejection_detail(monkeypatch):
    _isolated_account(monkeypatch)

    async def fresh_book(_symbol):
        return {
            "exchange": "nobitex",
            "symbol": "TESTIRT",
            "bids": [{"price": 999.0, "amount": 30_000.0}],
            "asks": [{"price": 1001.0, "amount": 30_000.0}],
        }

    def reject_open(_request):
        raise HTTPException(status_code=400, detail="سقف زیان روزانه/ریسک باز اجازه معامله جدید نمی‌دهد.")

    monkeypatch.setattr(main, "get_nobitex_orderbook", fresh_book)
    monkeypatch.setattr(main, "_paper_open_locked", reject_open)
    result = asyncio.run(main._auto_open_paper_candidate_async(_candidate()))

    assert result["rejected_reason"] == "paper_risk_or_ledger_rejected"
    assert result["rejection_status_code"] == 400
    assert "سقف زیان روزانه" in result["rejection_detail"]


def test_global_paper_open_rolls_back_memory_when_database_persist_fails(monkeypatch):
    account = main.new_global_paper_account(10_000.0)
    monkeypatch.setattr(main, "GLOBAL_PAPER_ACCOUNT", account)
    monkeypatch.setattr(main, "_paper_storage_is_durable", lambda: True)

    def fail_persist():
        raise RuntimeError("simulated database failure")

    monkeypatch.setattr(main, "_persist_global_paper_account", fail_persist)
    result = main._open_global_paper_trade(
        symbol="BTCUSDT", market="kraken_futures", side="LONG",
        entry=100.0, stop=98.0, target=104.0, score=90.0,
        quote_currency="USD",
    )

    assert result["rejected_reason"] == "global_paper_persistence_failed"
    assert account["positions"] == {}
    assert account["cash_usd"] == 10_000.0
    assert account["next_trade_id"] == 1


def test_global_paper_close_rolls_back_memory_when_database_persist_fails(monkeypatch):
    account = main.new_global_paper_account(10_000.0)
    opened = main.open_global_position(
        account, symbol="BTCUSDT", market="kraken_futures", side="LONG",
        entry_price=100.0, stop_price=98.0, target_price=104.0, score=90.0,
    )
    trade = opened["trade"]
    original_cash = account["cash_usd"]
    original_trade = dict(trade)
    monkeypatch.setattr(main, "GLOBAL_PAPER_ACCOUNT", account)

    def fail_persist():
        raise RuntimeError("simulated database failure")

    monkeypatch.setattr(main, "_persist_global_paper_account", fail_persist)
    try:
        main._close_global_paper_trade(trade["trade_id"], 105.0, "take_profit")
    except RuntimeError:
        pass
    else:
        raise AssertionError("database failure must be surfaced after rollback")

    assert account["cash_usd"] == original_cash
    assert account["positions"][trade["trade_id"]] == original_trade
    assert account["journal"] == []



def test_futures_technical_shortlist_honors_requested_limit():
    candidates = [{"symbol": f"PAIR{i}"} for i in range(34)]
    selected = main._select_technical_shortlist(candidates, 34)
    assert len(selected) == 34
    assert selected[-1]["symbol"] == "PAIR33"
    assert len(main._select_technical_shortlist(candidates, 10)) == 10


def test_technical_data_quality_diagnostics_explain_unavailable_frames():
    diagnostics = main._technical_data_quality_diagnostics([{
        "technical_analysis": {
            "5m": {"status": "unavailable", "reason": "candle_fetch_failed", "data_quality_flags": ["stale_snapshot"]},
            "15m": {"status": "analyzed", "reason": None, "data_quality_flags": []},
        },
        "timeframe_alignment_status": "skewed",
        "entry_price_alignment_status": "diverged",
    }])
    assert diagnostics["frame_statuses"] == {"5m:unavailable": 1, "15m:analyzed": 1}
    assert diagnostics["frame_reasons"]["5m:candle_fetch_failed"] == 1
    assert diagnostics["data_quality_flags"]["5m:stale_snapshot"] == 1
    assert diagnostics["timeframe_alignment"] == {"skewed": 1}
    assert diagnostics["entry_price_alignment"] == {"diverged": 1}


def test_global_futures_entry_refreshes_book_and_preserves_inverse_contract_metadata(monkeypatch):
    calls = []

    async def fresh_book(symbol):
        calls.append(symbol)
        return {"symbol": symbol, "contract_type": "inverse", "contract_size": 100.0}

    monkeypatch.setattr(main, "get_kraken_futures_orderbook", fresh_book)
    monkeypatch.setattr(main, "analyze_orderbook", lambda _book: {
        "status": "observed",
        "best_bid": 100.0,
        "best_ask": 100.1,
        "spread_percent": 0.1,
    })
    item = {
        "symbol": "PF_XBTUSD",
        "best_bid": 99.9,
        "best_ask": 100.0,
        "technical_analysis": {"15m": {"atr14": 2.0}},
        "contract_type": "linear",
        "contract_size": 1.0,
    }

    result = asyncio.run(main._fresh_global_futures_entry(item, "kraken", "LONG"))

    assert calls == ["PF_XBTUSD"]
    assert result["entry"] == 100.1
    assert result["contract_type"] == "inverse"
    assert result["contract_size"] == 100.0


def test_global_futures_entry_rejects_price_that_drifted_from_signal(monkeypatch):
    async def fresh_book(_symbol):
        return {"symbol": "PF_XBTUSD", "contract_type": "linear", "contract_size": 1.0}

    monkeypatch.setattr(main, "get_kraken_futures_orderbook", fresh_book)
    monkeypatch.setattr(main, "analyze_orderbook", lambda _book: {
        "status": "observed",
        "best_bid": 101.9,
        "best_ask": 102.0,
        "spread_percent": 0.1,
    })
    item = {
        "symbol": "PF_XBTUSD",
        "best_bid": 99.9,
        "best_ask": 100.0,
        "technical_analysis": {"15m": {"atr14": 2.0}},
    }

    result = asyncio.run(main._fresh_global_futures_entry(item, "kraken", "LONG"))
    assert result["rejected_reason"] == "fresh_price_diverged_from_signal"


def test_daily_realized_summary_separates_gross_loss_from_net_pnl(monkeypatch):
    monkeypatch.setattr(main, "PAPER_ACCOUNT", {"journal": [
        {"closed_at": "2027-01-01T08:00:00+00:00", "realized_pnl_toman": -200.0},
        {"closed_at": "2027-01-01T09:00:00+00:00", "realized_pnl_toman": 150.0},
        {"closed_at": "2026-12-31T23:59:00+00:00", "realized_pnl_toman": -900.0},
    ]})
    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
    summary = main._paper_daily_realized_summary(now)

    assert summary == {
        "gross_loss_toman": 200.0,
        "gross_profit_toman": 150.0,
        "net_pnl_toman": -50.0,
        "closed_trade_count": 2,
    }



def test_scan_interval_waits_only_until_next_fixed_start_time(monkeypatch):
    monkeypatch.setattr(main.time, "monotonic", lambda: 130.0)
    assert main._scan_interval_sleep_seconds(100.0, 60.0) == 30.0
    assert main._scan_interval_sleep_seconds(100.0, 30.0) == 0.0



def test_fresh_nobitex_usdt_entry_rechecks_executable_ask(monkeypatch):
    async def fresh_book(symbol):
        assert symbol == "BTCUSDT"
        return {"symbol": symbol}

    monkeypatch.setattr(main, "get_nobitex_orderbook", fresh_book)
    monkeypatch.setattr(main, "analyze_orderbook", lambda _book: {
        "status": "observed",
        "best_bid": 99.9,
        "best_ask": 100.0,
        "spread_percent": 0.1,
        "min_side_notional_top10": 5_000.0,
    })
    item = {
        "symbol": "BTCUSDT",
        "best_ask": 100.0,
        "technical_analysis": {"15m": {"atr14": 2.0}},
    }

    result = asyncio.run(main._fresh_nobitex_usdt_entry(item))
    assert result["entry"] == 100.0
    assert result["best_bid"] == 99.9


def test_fresh_nobitex_usdt_entry_rejects_price_drift(monkeypatch):
    async def fresh_book(_symbol):
        return {"symbol": "BTCUSDT"}

    monkeypatch.setattr(main, "get_nobitex_orderbook", fresh_book)
    monkeypatch.setattr(main, "analyze_orderbook", lambda _book: {
        "status": "observed",
        "best_bid": 101.9,
        "best_ask": 102.0,
        "spread_percent": 0.1,
        "min_side_notional_top10": 5_000.0,
    })
    item = {
        "symbol": "BTCUSDT",
        "best_ask": 100.0,
        "technical_analysis": {"15m": {"atr14": 2.0}},
    }

    result = asyncio.run(main._fresh_nobitex_usdt_entry(item))
    assert result["rejected_reason"] == "usdt_fresh_price_diverged_from_signal"


def test_global_paper_daily_gross_loss_guard_blocks_excess_risk(monkeypatch):
    account = main.new_global_paper_account(10_000.0)
    account["journal"].append({
        "closed_at": datetime.now(timezone.utc).isoformat(),
        "realized_pnl_usd": -160.0,
    })
    monkeypatch.setattr(main, "GLOBAL_PAPER_ACCOUNT", account)
    monkeypatch.setattr(main, "_paper_storage_is_durable", lambda: True)

    result = main._open_global_paper_trade(
        symbol="BTCUSDT", market="nobitex_usdt_spot", side="LONG",
        entry=100.0, stop=98.0, target=104.0, score=90.0,
        quote_currency="USDT",
    )

    assert result["rejected_reason"] == "global_daily_loss_limit"
    assert result["daily_realized_loss_usd"] == 160.0
    assert account["positions"] == {}


def test_global_paper_daily_gross_loss_guard_allows_entry_within_budget(monkeypatch):
    account = main.new_global_paper_account(10_000.0)
    account["journal"].append({
        "closed_at": datetime.now(timezone.utc).isoformat(),
        "realized_pnl_usd": -100.0,
    })
    monkeypatch.setattr(main, "GLOBAL_PAPER_ACCOUNT", account)
    monkeypatch.setattr(main, "_paper_storage_is_durable", lambda: True)
    monkeypatch.setattr(main, "_persist_global_paper_account", lambda: None)

    result = main._open_global_paper_trade(
        symbol="BTCUSDT", market="nobitex_usdt_spot", side="LONG",
        entry=100.0, stop=98.0, target=104.0, score=90.0,
        quote_currency="USDT",
    )

    assert result.get("trade")
    assert len(account["positions"]) == 1
