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
