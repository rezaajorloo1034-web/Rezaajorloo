from fastapi.testclient import TestClient

from app.main import app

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
