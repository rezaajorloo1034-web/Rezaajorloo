from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from .config import settings
from .risk import size_position
from .exchanges.nobitex import get_orderbook, ExchangeDataError

app = FastAPI(title="Hamrah-trader API", version="0.2.0",
              description="Paper-trading foundation. No live orders are supported.")

class SizingRequest(BaseModel):
    entry: float = Field(gt=0)
    stop: float = Field(gt=0)
    capital_toman: float = Field(gt=0)

@app.get("/health")
def health():
    return {"status": "ok", "mode": settings.trading_mode,
            "live_trading_enabled": False}

@app.get("/risk/limits")
def risk_limits():
    return {
        "mode": settings.trading_mode,
        "max_risk_per_trade_toman": settings.max_risk_per_trade_toman,
        "max_open_risk_toman": settings.max_open_risk_toman,
        "max_daily_loss_toman": settings.max_daily_loss_toman,
        "max_open_positions": settings.max_open_positions,
        "live_trading_enabled": False,
    }

@app.post("/risk/size")
def calculate_size(request: SizingRequest):
    result = size_position(request.entry, request.stop, request.capital_toman)
    if not result.allowed:
        raise HTTPException(status_code=400, detail=result.reason)
    return {
        "allowed": result.allowed,
        "quantity": round(result.quantity, 8),
        "position_value_toman": round(result.position_value, 2),
        "planned_loss_toman": round(result.planned_loss, 2),
        "message": result.reason,
    }

@app.get("/market/nobitex/{symbol}")
async def nobitex_orderbook(symbol: str):
    try:
        return await get_orderbook(symbol)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ExchangeDataError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

@app.get("/exchanges/status")
def exchanges_status():
    return {
        "nobitex": {"connected": True, "mode": "public_read_only"},
        "ramzinex": {"connected": False, "mode": "pending_official_api_verification"},
        "trading_mode": "paper",
        "live_trading_enabled": False,
    }
