def test_global_market_routes_and_paper_ledger_are_exposed():
    from app.main import app

    paths = app.openapi()["paths"]
    assert "/scan/binance/futures/opportunities" in paths
    assert "/scan/kraken/futures/opportunities" in paths
    assert "/scan/bybit/futures/opportunities" in paths
    assert "/scan/forex/opportunities" in paths
    assert "/paper/global/account" in paths
    assert "/paper/global/journal" in paths
