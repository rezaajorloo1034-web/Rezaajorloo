from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field
from .config import settings
from .risk import size_position
from .scanner import analyze_orderbook
from .exchanges.nobitex import get_orderbook as get_nobitex_orderbook, ExchangeDataError as NobitexDataError
from .exchanges.ramzinex import get_pairs as get_ramzinex_pairs, get_orderbook as get_ramzinex_orderbook, ExchangeDataError as RamzinexDataError

app = FastAPI(title="Hamrah-trader API", version="0.5.0",
              description="Read-only market scanner and paper-trading foundation. No live orders.")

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
        return await get_nobitex_orderbook(symbol)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except NobitexDataError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

@app.get("/scan/nobitex")
async def scan_nobitex_multiple(
    symbols: str = Query("BTCIRT,ETHIRT", description="نمادها با ویرگول جدا شوند؛ حداکثر ۲۰ نماد")
):
    requested = [item.strip().upper() for item in symbols.split(",") if item.strip()]
    if not requested:
        raise HTTPException(status_code=400, detail="حداقل یک نماد وارد کنید.")
    if len(requested) > 20:
        raise HTTPException(status_code=400, detail="در هر درخواست حداکثر ۲۰ نماد مجاز است.")
    if any(not item.isalnum() or len(item) > 24 for item in requested):
        raise HTTPException(status_code=400, detail="یکی از نمادها نامعتبر است.")

    results = []
    # Sequential requests reduce pressure on the exchange's public API.
    for symbol in dict.fromkeys(requested):
        try:
            book = await get_nobitex_orderbook(symbol)
            results.append(analyze_orderbook(book))
        except (ValueError, NobitexDataError) as exc:
            results.append({
                "exchange": "nobitex",
                "symbol": symbol,
                "status": "unavailable",
                "trade_signal": None,
                "message": str(exc),
            })

    observed = sum(1 for item in results if item.get("status") == "observed")
    return {
        "exchange": "nobitex",
        "requested_count": len(dict.fromkeys(requested)),
        "observed_count": observed,
        "results": results,
        "trading_mode": "paper",
        "live_trading_enabled": False,
        "message": "نتایج فقط شاخص دفتر سفارش هستند و سیگنال قطعی خرید یا فروش محسوب نمی‌شوند.",
    }

@app.get("/scan/nobitex/{symbol}")
async def scan_nobitex(symbol: str):
    try:
        return analyze_orderbook(await get_nobitex_orderbook(symbol))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except NobitexDataError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

@app.get("/market/ramzinex/pairs")
async def ramzinex_pairs():
    try:
        return {"exchange": "ramzinex", "pairs": await get_ramzinex_pairs(),
                "verification": "provisional_community_reference_check_official_docs"}
    except RamzinexDataError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

@app.get("/market/ramzinex/{pair_id}")
async def ramzinex_orderbook(pair_id: int):
    try:
        return await get_ramzinex_orderbook(pair_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RamzinexDataError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

@app.get("/scan/ramzinex/{pair_id}")
async def scan_ramzinex(pair_id: int):
    try:
        return analyze_orderbook(await get_ramzinex_orderbook(pair_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RamzinexDataError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

@app.get("/exchanges/status")
def exchanges_status():
    return {
        "nobitex": {"connected": True, "mode": "public_read_only"},
        "ramzinex": {"connected": "provisional", "mode": "public_read_only_unverified"},
        "trading_mode": "paper",
        "live_trading_enabled": False,
    }
