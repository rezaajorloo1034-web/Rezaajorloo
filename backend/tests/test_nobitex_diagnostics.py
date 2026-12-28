import asyncio

import httpx
from fastapi.testclient import TestClient

from app import diagnostics
from app.main import app


client = TestClient(app)


def test_orderbook_diagnostic_validator_accepts_public_book():
    result = diagnostics._validate_orderbook({
        "status": "ok",
        "bids": [["100", "2"]],
        "asks": [["101", "3"]],
    })
    assert result == {"ok": True, "bid_levels": 1, "ask_levels": 1}


def test_candle_diagnostic_validator_rejects_mismatched_arrays():
    result = diagnostics._validate_candles({
        "s": "ok",
        "t": [1, 2],
        "o": [1, 2],
        "h": [1, 2],
        "l": [1, 2],
        "c": [1],
        "v": [1, 2],
    })
    assert result == {"ok": False, "error_code": "empty_or_mismatched_candles"}


def test_probe_sanitizes_connection_errors():
    class FailingClient:
        async def get(self, *args, **kwargs):
            raise httpx.ConnectError("private network detail must not be returned")

    result = asyncio.run(diagnostics._probe(
        FailingClient(),
        "single_orderbook",
        "/v3/orderbook/BTCIRT",
        diagnostics._validate_orderbook,
    ))
    assert result["ok"] is False
    assert result["error_code"] == "connection_error"
    assert "private network detail" not in str(result)


def test_diagnostics_endpoint_is_read_only_and_uses_short_cache(monkeypatch):
    async def fake_checks():
        return {
            "service": "nobitex_public_api",
            "base_host": "apiv2.nobitex.ir",
            "checked_at": "2026-12-28T00:00:00+00:00",
            "checks": [{"name": "single_orderbook", "ok": True}],
            "all_checks_passed": True,
            "trading_mode": "paper",
            "live_trading_enabled": False,
            "read_only": True,
        }

    monkeypatch.setattr(diagnostics, "_run_checks", fake_checks)
    monkeypatch.setattr(diagnostics, "_cached_result", None)
    monkeypatch.setattr(diagnostics, "_cached_at", 0.0)

    first = client.get("/diagnostics/nobitex")
    second = client.get("/diagnostics/nobitex")

    assert first.status_code == 200
    assert first.json()["cache_hit"] is False
    assert first.json()["read_only"] is True
    assert first.json()["live_trading_enabled"] is False
    assert second.status_code == 200
    assert second.json()["cache_hit"] is True
