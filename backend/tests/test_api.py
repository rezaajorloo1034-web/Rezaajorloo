from fastapi.testclient import TestClient

from app.main import app, _compact_opportunity_result

client = TestClient(app)


def test_health_is_paper_only():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["mode"] == "paper"
    assert response.json()["live_trading_enabled"] is False


def test_risk_limits_are_visible_and_positive():
    response = client.get("/risk/limits")
    assert response.status_code == 200
    body = response.json()
    assert body["live_trading_enabled"] is False
    assert body["max_risk_per_trade_toman"] > 0
    assert body["max_open_risk_toman"] > 0


def test_invalid_sizing_request_is_rejected():
    response = client.post("/risk/size", json={
        "entry": 100,
        "stop": 110,
        "capital_toman": 1_000_000,
    })
    assert response.status_code == 400



def test_opportunity_scanner_defaults_to_40_symbols_and_caps_at_40():
    schema = app.openapi()
    params = schema["paths"]["/scan/nobitex/opportunities"]["get"]["parameters"]
    by_name = {item["name"]: item for item in params}

    assert by_name["limit"]["schema"]["default"] == 40
    assert by_name["limit"]["schema"]["maximum"] == 40
    assert by_name["candle_limit"]["schema"]["default"] == 40
    assert by_name["candle_limit"]["schema"]["maximum"] == 40



def test_opportunity_scanner_exposes_compact_summary_view():
    schema = app.openapi()
    params = schema["paths"]["/scan/nobitex/opportunities"]["get"]["parameters"]
    by_name = {item["name"]: item for item in params}

    assert by_name["view"]["schema"]["default"] == "full"
    assert by_name["view"]["schema"]["pattern"] == "^(full|summary)$"



def test_compact_opportunity_result_preserves_data_quality_diagnostics():
    item = {
        "symbol": "TESTIRT",
        "classification": "technical_data_unavailable",
        "trade_signal": None,
        "technical_analysis": {
            "5m": {
                "status": "insufficient_data",
                "candle_count": 80,
                "atr14": 0.0,
                "snapshot_age_seconds": 120,
                "max_snapshot_age_seconds": 600,
                "resolution": "5",
                "data_quality_flags": ["non_positive_atr"],
                "volume_diagnostics": {
                    "latest_candle_volume": 0.0,
                    "previous_20_average_volume": 0.0,
                    "previous_20_nonzero_candle_count": 0,
                    "previous_20_zero_candle_count": 20,
                    "last_nonzero_candle_age": 25,
                },
                "message": "ATR صفر است",
            },
            "15m": {
                "status": "analyzed",
                "candle_count": 80,
                "atr14": 12.5,
                "latest_closed_candle_time": 1_800_000_000,
                "snapshot_age_seconds": 700,
                "max_snapshot_age_seconds": 900,
                "resolution": "15",
                "data_quality_flags": [],
            },
        },
    }

    result = _compact_opportunity_result(item)

    assert result["timeframes"]["5m"]["atr14"] == 0.0
    assert result["timeframes"]["5m"]["data_quality_flags"] == ["non_positive_atr"]
    assert result["timeframes"]["5m"]["max_snapshot_age_seconds"] == 600
    assert result["timeframes"]["5m"]["volume_diagnostics"]["previous_20_zero_candle_count"] == 20
    assert result["timeframes"]["15m"]["atr14"] == 12.5
    assert result["timeframes"]["15m"]["latest_closed_candle_time"] == 1_800_000_000
    assert result["timeframes"]["15m"]["max_snapshot_age_seconds"] == 900
    assert result["trade_signal"] is None
