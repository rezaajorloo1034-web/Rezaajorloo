from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field
from .config import settings
from .risk import size_position
from .scanner import analyze_orderbook
from .exchanges.nobitex import get_orderbook as get_nobitex_orderbook, get_all_orderbooks as get_all_nobitex_orderbooks, ExchangeDataError as NobitexDataError
from .exchanges.ramzinex import get_pairs as get_ramzinex_pairs, get_orderbook as get_ramzinex_orderbook, ExchangeDataError as RamzinexDataError

app = FastAPI(title="Hamrah-trader API", version="0.7.0",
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

@app.get("/scan/nobitex/markets")
async def scan_nobitex_markets(
    quote: str = Query("IRT", description="ارز مظنه: IRT یا USDT"),
    limit: int = Query(20, ge=1, le=50, description="حداکثر تعداد نتایج رتبه‌بندی‌شده"),
    max_spread_percent: float = Query(0.5, ge=0, le=10, description="حداکثر فاصله خریدوفروش به درصد"),
    min_side_notional: float = Query(0, ge=0, description="حداقل عمق هر سمت در ۱۰ ردیف اول؛ IRT برحسب تومان و USDT برحسب تتر"),
    fee_percent_per_side: float = Query(0, ge=0, le=5, description="کارمزد تخمینی هر سمت به درصد؛ نرخ واقعی حساب کاربر را وارد کنید"),
    slippage_buffer_percent: float = Query(0, ge=0, le=10, description="حاشیه لغزش تخمینی رفت‌وبرگشت به درصد؛ مقدار فرضی کاربر"),
    min_trade_notional: float = Query(0, ge=0, description="حداقل ارزش معامله موردنظر؛ IRT برحسب تومان و USDT برحسب تتر"),
):
    quote = quote.strip().upper()
    if quote not in {"IRT", "USDT"}:
        raise HTTPException(status_code=400, detail="فعلاً فقط بازارهای IRT و USDT پشتیبانی می‌شوند.")

    try:
        all_books = await get_all_nobitex_orderbooks()
    except NobitexDataError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    selected = [book for symbol, book in all_books.items() if symbol.endswith(quote)]
    analyzed = []
    round_trip_fee = fee_percent_per_side * 2
    for book in selected:
        item = analyze_orderbook(book)
        if item.get("status") == "observed":
            bid_depth = sum(level["price"] * level["amount"] for level in book["bids"][:10])
            ask_depth = sum(level["price"] * level["amount"] for level in book["asks"][:10])
            min_depth = min(bid_depth, ask_depth)
            estimated_cost = (
                item["spread_percent"] + round_trip_fee + slippage_buffer_percent
            )
            item["bid_notional_top10"] = round(bid_depth, 2)
            item["ask_notional_top10"] = round(ask_depth, 2)
            item["min_side_notional_top10"] = round(min_depth, 2)
            item["estimated_round_trip_fee_percent"] = round(round_trip_fee, 10)
            item["slippage_buffer_percent"] = round(slippage_buffer_percent, 5)
            item["estimated_total_cost_percent"] = round(estimated_cost, 10)
            item["screening_candidate"] = (
                item["spread_percent"] <= max_spread_percent
                and min_depth >= min_side_notional
                and min_depth >= min_trade_notional
            )
        analyzed.append(item)

    observed = [item for item in analyzed if item.get("status") == "observed"]
    invalid_statuses = {"invalid_data", "crossed_or_invalid_book", "insufficient_data"}
    invalid_books = [item for item in analyzed if item.get("status") in invalid_statuses]
    candidates = [item for item in observed if item.get("screening_candidate")]
    candidates.sort(key=lambda item: (
        item.get("estimated_total_cost_percent", float("inf")),
        -item.get("min_side_notional_top10", 0),
    ))
    ranked = candidates[:limit]

    return {
        "exchange": "nobitex",
        "quote_currency": quote,
        "available_market_count": len(selected),
        "observed_market_count": len(observed),
        "invalid_market_count": len(invalid_books),
        "invalid_market_examples": [
            {
                "symbol": item.get("symbol"),
                "status": item.get("status"),
                "message": item.get("message"),
                "best_bid": item.get("best_bid"),
                "best_ask": item.get("best_ask"),
            }
            for item in invalid_books[:10]
        ],
        "candidate_count": len(candidates),
        "returned_count": len(ranked),
        "filters": {
            "max_spread_percent": max_spread_percent,
            "min_side_notional_top10": min_side_notional,
            "min_trade_notional": min_trade_notional,
            "fee_percent_per_side": fee_percent_per_side,
            "estimated_round_trip_fee_percent": round(round_trip_fee, 5),
            "slippage_buffer_percent": slippage_buffer_percent,
            "depth_unit": "toman" if quote == "IRT" else "USDT",
        },
        "ranking_method": "ابتدا حذف بازارهای خارج از حد فاصله خریدوفروش یا عمق موردنیاز؛ سپس کمترین هزینه تخمینی رفت‌وبرگشت (فاصله دفتر سفارش + دو سمت کارمزد تخمینی + حاشیه لغزش واردشده) و در هزینه برابر، عمق بیشتر در هر دو سمت.",
        "cost_estimates_are_user_inputs": True,
        "fees_included": fee_percent_per_side > 0,
        "slippage_estimated": slippage_buffer_percent > 0,
        "results": ranked,
        "trading_mode": "paper",
        "live_trading_enabled": False,
        "message": "کارمزد و لغزش فقط برآوردهای قابل تنظیم کاربر هستند، نه نرخ تأییدشده حساب یا لغزش واقعی اجرا. عمق ۱۰ ردیف اول تضمین پرشدن سفارش نیست. حداقل ارزش معامله فقط با عمق نمایشی مقایسه می‌شود. این خروجی سیگنال خریدوفروش یا تضمین سود نیست.",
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
