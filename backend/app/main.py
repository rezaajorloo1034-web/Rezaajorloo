import asyncio
import os
import math
import logging
import threading
import time
import hmac
import httpx
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from fastapi import FastAPI, HTTPException, Query, Header, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from .config import settings
from .risk import size_position
from .scanner import analyze_orderbook, analyze_candles, score_opportunity, score_directional_opportunity, analyze_price_action_candles, score_price_action_opportunity, check_entry_price_alignment
from .exchanges.nobitex import get_orderbook as get_nobitex_orderbook, get_all_orderbooks as get_all_nobitex_orderbooks, get_ohlc_history as get_nobitex_ohlc_history, ExchangeDataError as NobitexDataError
from .exchanges.ramzinex import get_pairs as get_ramzinex_pairs, get_orderbook as get_ramzinex_orderbook, ExchangeDataError as RamzinexDataError
from .diagnostics import router as diagnostics_router
from .macro import get_usd_market_context
from .exchanges.binance import get_spot_universe as get_binance_spot_universe, get_orderbook as get_binance_orderbook, get_klines as get_binance_klines, ExchangeDataError as BinanceDataError
from .exchanges.binance_futures import get_futures_universe, get_futures_orderbook, get_futures_klines, get_mark_price as get_binance_futures_mark_price, BinanceFuturesError
from .exchanges.kraken_futures import get_universe as get_kraken_futures_universe, get_orderbook as get_kraken_futures_orderbook, get_candles as get_kraken_futures_candles, get_mark_price as get_kraken_futures_mark_price, KrakenFuturesError
from .exchanges.bybit import get_universe as get_bybit_futures_universe, get_orderbook as get_bybit_futures_orderbook, get_klines as get_bybit_futures_klines, get_mark_price as get_bybit_futures_mark_price, BybitMarketDataError
from .global_paper import new_account as new_global_paper_account, open_position as open_global_position, close_position as close_global_position, mark_position as mark_global_position, account_snapshot as global_account_snapshot
from .exchanges.twelvedata import DEFAULT_FX_SYMBOLS, is_configured as twelvedata_is_configured, get_fx_candles, get_fx_quote, TwelveDataError

logger = logging.getLogger("hamrah_trader.paper")
logger.setLevel(logging.INFO)  # Ensure application scan diagnostics are emitted under Uvicorn.


class UTF8JSONResponse(JSONResponse):
    """JSON response with an explicit UTF-8 charset for clients that mis-detect JSON encoding."""
    media_type = "application/json; charset=utf-8"


app = FastAPI(
    title="Hamrah-trader API",
    version="0.7.0",
    description="Read-only market scanner and paper-trading foundation. No live orders.",
    default_response_class=UTF8JSONResponse,
)

app.include_router(diagnostics_router)


@app.get("/market/macro/usd")
async def usd_market_context():
    """Read-only Tehran free-market USD direction; no exchange orders."""
    return await get_usd_market_context()

# A 5m feed is considered stale after two missed closes; a 15m feed after one.
# Timeframes are evaluated on their own latest CLOSED candle, not forced back
# to an older common timestamp. Confirmation also checks the timestamp skew.
TIMEFRAME_MAX_AGE_INTERVALS = {"5": 2, "15": 1}
MAX_TIMEFRAME_SKEW_SECONDS = 900
PRESSURE_HISTORY_WINDOW_SECONDS = 900
PRESSURE_HISTORY_MAX_SAMPLES = 5
ORDERBOOK_PRESSURE_HISTORY: dict[str, list[dict[str, Any]]] = {}
PAPER_ACCOUNT_LOCK = threading.RLock()
PAPER_RISK_SAFETY_FACTOR = 0.90
PAPER_MAX_POSITION_EXPOSURE_PERCENT = 25.0
PAPER_FEE_PERCENT_PER_SIDE = 0.25
PAPER_SLIPPAGE_BUFFER_PERCENT_ROUND_TRIP = 0.10
PAPER_API_TOKEN = os.getenv("PAPER_API_TOKEN", "").strip()


TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()


async def _send_telegram_alert(message: str) -> bool:
    """Send a short operational alert; never expose credentials in logs or responses."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            response = await client.post(
                url,
                json={"chat_id": TELEGRAM_CHAT_ID, "text": message, "disable_web_page_preview": True},
            )
            response.raise_for_status()
            payload = response.json()
            return bool(payload.get("ok"))
    except (httpx.HTTPError, ValueError):
        return False


def _telegram_notification_status() -> dict[str, Any]:
    configured = bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)
    return {
        "provider": "telegram",
        "configured": configured,
        "bot_token_configured": bool(TELEGRAM_BOT_TOKEN),
        "chat_id_configured": bool(TELEGRAM_CHAT_ID),
        "delivery": "enabled" if configured else "awaiting_render_environment_variables",
        "required_environment_variables": ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"],
        "message": "برای دریافت اعلان فوری، ربات تلگرام باید با BotFather ساخته شود، کاربر باید یک پیام به آن بفرستد و دو متغیر محیطی در Render تنظیم شوند." if not configured else "ارسال اعلان تلگرام پیکربندی شده است.",
    }


def _timestamp_age_seconds(value: Any) -> float | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - parsed.astimezone(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def _paper_health_snapshot() -> dict[str, Any]:
    """Report worker freshness and persistence readiness without mutating trading state."""
    scan_age = _timestamp_age_seconds(PAPER_AUTO_SCAN_STATE.get("last_completed_at"))
    monitor_age = _timestamp_age_seconds(PAPER_MONITOR_STATE.get("last_check_at"))
    scan_task_running = PAPER_AUTO_SCAN_TASK is not None and not PAPER_AUTO_SCAN_TASK.done()
    monitor_task_running = PAPER_MONITOR_TASK is not None and not PAPER_MONITOR_TASK.done()
    scan_fresh_limit = max(PAPER_AUTO_SCAN_INTERVAL_SECONDS * 3, 180)
    monitor_fresh_limit = max(PAPER_MONITOR_INTERVAL_SECONDS * 3, 45)
    scan_fresh = scan_age is not None and scan_age <= scan_fresh_limit
    monitor_fresh = monitor_age is not None and monitor_age <= monitor_fresh_limit
    durable_storage_ready = _paper_storage_is_durable()

    checks = {
        "market_scan_worker_running": scan_task_running,
        "market_scan_recent": scan_fresh,
        "position_monitor_running": monitor_task_running,
        "position_monitor_recent": monitor_fresh,
        "postgres_persistence_configured": durable_storage_ready,
        "telegram_configured": bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID),
        "live_trading_enabled": False,
    }
    issues = []
    if not scan_task_running:
        issues.append("market_scan_worker_stopped")
    if not scan_fresh:
        issues.append("market_scan_stale_or_not_started")
    if not monitor_task_running:
        issues.append("position_monitor_stopped")
    if not monitor_fresh:
        issues.append("position_monitor_stale_or_not_started")
    if PAPER_AUTO_SCAN_STATE.get("last_error"):
        issues.append("last_market_scan_failed")
    if PAPER_MONITOR_STATE.get("last_error"):
        issues.append("last_position_monitor_failed")
    if not durable_storage_ready:
        issues.append("postgres_persistence_not_ready")

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "status": "healthy" if not issues else "degraded",
        "checks": checks,
        "issues": issues,
        "market_scan_age_seconds": round(scan_age, 1) if scan_age is not None else None,
        "market_scan_stale_after_seconds": scan_fresh_limit,
        "position_monitor_age_seconds": round(monitor_age, 1) if monitor_age is not None else None,
        "position_monitor_stale_after_seconds": monitor_fresh_limit,
        "last_market_scan_error": PAPER_AUTO_SCAN_STATE.get("last_error"),
        "last_position_monitor_error": PAPER_MONITOR_STATE.get("last_error"),
        "storage_mode": _storage_description(),
        "notification": _telegram_notification_status(),
        "live_trading_enabled": False,
    }


async def _paper_health_report_loop():
    """Check operational health and send a daily Telegram summary when configured."""
    loop = asyncio.get_running_loop()
    last_daily_report = loop.time()
    last_alerted_status = None
    while True:
        try:
            snapshot = _paper_health_snapshot()
            PAPER_HEALTH_STATE["last_check_at"] = snapshot["generated_at"]
            PAPER_HEALTH_STATE["last_status"] = snapshot["status"]
            PAPER_HEALTH_STATE["checks_count"] += 1

            if snapshot["status"] == "degraded" and last_alerted_status != "degraded":
                message = (
                    "⚠️ وضعیت سلامت همراه‌تریدر: نیازمند بررسی\n"
                    f"موارد: {', '.join(snapshot['issues'])}\n"
                    f"سن آخرین اسکن: {snapshot['market_scan_age_seconds']} ثانیه\n"
                    f"سن آخرین پایش معامله: {snapshot['position_monitor_age_seconds']} ثانیه\n"
                    "حالت معاملات واقعی: خاموش"
                )
                if await _send_telegram_alert(message):
                    PAPER_HEALTH_STATE["last_alert_at"] = datetime.now(timezone.utc).isoformat()
                last_alerted_status = "degraded"
            elif snapshot["status"] == "healthy":
                last_alerted_status = "healthy"

            if loop.time() - last_daily_report >= PAPER_HEALTH_DAILY_REPORT_INTERVAL_SECONDS:
                account = paper_account()
                journal = paper_journal()
                closed = journal.get("trades", [])
                realized = sum(float(item.get("realized_pnl_toman", 0.0)) for item in closed)
                summary = PAPER_AUTO_SCAN_STATE.get("last_scan_summary") or {}
                report = (
                    "📊 گزارش روزانه همراه‌تریدر (Paper)\n"
                    f"وضعیت سلامت: {snapshot['status']}\n"
                    f"تعداد بررسی سلامت: {PAPER_HEALTH_STATE['checks_count']}\n"
                    f"تعداد اسکن ثبت‌شده: {PAPER_AUTO_SCAN_STATE.get('scan_count', 0)}\n"
                    f"بازارهای در دسترس در آخرین اسکن: {summary.get('available_market_count', 'نامشخص')}\n"
                    f"بازارهای مشاهده‌شده: {summary.get('observed_market_count', 'نامشخص')}\n"
                    f"معاملات باز: {account.get('open_position_count', len(account.get('positions', [])))}\n"
                    f"معاملات بسته‌شده: {len(closed)}\n"
                    f"سود/زیان تحقق‌یافته تجمعی: {realized:,.0f} تومان\n"
                    f"موارد نیازمند بررسی: {', '.join(snapshot['issues']) or 'ندارد'}\n"
                    f"ذخیره‌سازی: {snapshot['storage_mode']}\n"
                    "معاملات واقعی: غیرفعال"
                )
                sent = await _send_telegram_alert(report)
                PAPER_HEALTH_STATE["daily_report_delivery"] = "sent" if sent else (
                    "awaiting_telegram_configuration" if not snapshot["checks"]["telegram_configured"] else "send_failed"
                )
                if sent:
                    PAPER_HEALTH_STATE["last_daily_report_at"] = datetime.now(timezone.utc).isoformat()
                last_daily_report = loop.time()
        except Exception as exc:
            # Health reporting must never terminate the trading monitor or scanner.
            PAPER_HEALTH_STATE["last_reporting_error"] = str(exc)[:240]
        await asyncio.sleep(PAPER_HEALTH_CHECK_INTERVAL_SECONDS)


def require_paper_api_token(authorization: str | None = Header(default=None)):
    if not PAPER_API_TOKEN:
        raise HTTPException(
            status_code=503,
            detail="برای فعال‌کردن عملیات تغییردهنده حساب آزمایشی، PAPER_API_TOKEN باید در محیط سرویس تنظیم شود.",
        )
    scheme, separator, supplied_token = (authorization or "").partition(" ")
    if (
        not separator
        or scheme.lower() != "bearer"
        or not hmac.compare_digest(supplied_token, PAPER_API_TOKEN)
    ):
        raise HTTPException(status_code=401, detail="توکن دسترسی حساب آزمایشی معتبر نیست.")



def _record_orderbook_pressure(symbol: str, pressure: str, observed_at: int) -> dict[str, Any]:
    """Track recent order-book pressure in process memory; persistence is intentionally advisory."""
    key = symbol.upper()
    samples = [
        sample for sample in ORDERBOOK_PRESSURE_HISTORY.get(key, [])
        if 0 <= observed_at - int(sample["timestamp"]) <= PRESSURE_HISTORY_WINDOW_SECONDS
    ]
    if samples and int(samples[-1]["timestamp"]) == observed_at:
        samples[-1]["pressure"] = pressure
    else:
        samples.append({"timestamp": observed_at, "pressure": pressure})
    samples = samples[-PRESSURE_HISTORY_MAX_SAMPLES:]
    ORDERBOOK_PRESSURE_HISTORY[key] = samples
    consecutive_buy_scans = 0
    consecutive_sell_scans = 0
    for sample in reversed(samples):
        if sample["pressure"] != "buy_side":
            break
        consecutive_buy_scans += 1
    for sample in reversed(samples):
        if sample["pressure"] != "sell_side":
            break
        consecutive_sell_scans += 1
    return {
        "sample_count": len(samples),
        "buy_side_sample_count": sum(1 for sample in samples if sample["pressure"] == "buy_side"),
        "sell_side_sample_count": sum(1 for sample in samples if sample["pressure"] == "sell_side"),
        "consecutive_buy_scans": consecutive_buy_scans,
        "consecutive_sell_scans": consecutive_sell_scans,
        "persistent_buy_pressure": consecutive_buy_scans >= 3,
        "persistent_sell_pressure": consecutive_sell_scans >= 3,
        "persistent_pressure": consecutive_buy_scans >= 3 or consecutive_sell_scans >= 3,
        "window_seconds": PRESSURE_HISTORY_WINDOW_SECONDS,
        "storage": "process_memory",
    }


def _timeframe_snapshot_freshness(resolution: str, now_ts: int, latest_close_time: int) -> dict:
    interval = {"5": 300, "15": 900, "60": 3600}.get(resolution)
    if interval is None:
        return {"age_seconds": now_ts - latest_close_time, "max_age_seconds": 0, "is_fresh": False}
    age_seconds = now_ts - latest_close_time
    max_age_seconds = interval * (2 if resolution == "60" else TIMEFRAME_MAX_AGE_INTERVALS[resolution])
    return {
        "age_seconds": age_seconds,
        "max_age_seconds": max_age_seconds,
        "is_fresh": 0 <= age_seconds <= max_age_seconds,
    }


def _compact_opportunity_result(item: dict[str, Any]) -> dict[str, Any]:
    """Return a phone-friendly summary without dropping safety-relevant scan outcomes."""
    technical = item.get("technical_analysis") or {}
    compact_timeframes = {}
    for key in ("5m", "15m"):
        frame = technical.get(key)
        if not isinstance(frame, dict):
            compact_timeframes[key] = None
            continue
        compact_timeframes[key] = {
            field: frame.get(field)
            for field in (
                "status", "candle_count", "last_close", "rsi14", "ema20", "ema50",
                "atr14", "volume_ratio_vs_20", "volume_diagnostics", "technical_score", "setup",
                "entry_reference", "suggested_stop_reference",
                "suggested_target_reference", "theoretical_quantity",
                "theoretical_position_value_toman", "theoretical_planned_loss_toman",
                "latest_closed_candle_time", "snapshot_age_seconds",
                "max_snapshot_age_seconds", "resolution", "data_quality_flags", "message",
            )
            if field in frame
        }
    persistence = item.get("pressure_persistence") or {}
    return {
        "symbol": item.get("symbol"),
        "price_change_24h_toman": item.get("price_change_24h_toman"),
        "price_change_24h_percent": item.get("price_change_24h_percent"),
        "trend_24h": item.get("trend_24h"),
        "market_momentum_24h_status": item.get("market_momentum_24h_status"),
        "classification": item.get("classification"),
        "classification_label": item.get("classification_label"),
        "opportunity_score": item.get("opportunity_score"),
        "spread_percent": item.get("spread_percent"),
        "estimated_total_cost_percent": item.get("estimated_total_cost_percent"),
        "min_side_notional_top10": item.get("min_side_notional_top10"),
        "orderbook_imbalance": item.get("orderbook_imbalance"),
        "orderbook_pressure": item.get("orderbook_pressure"),
        "persistent_buy_pressure": persistence.get("persistent_buy_pressure", False),
        "consecutive_buy_scans": persistence.get("consecutive_buy_scans", 0),
        "timeframe_alignment_status": item.get("timeframe_alignment_status"),
        "entry_price_alignment_status": item.get("entry_price_alignment_status"),
        "timeframes": compact_timeframes,
        "trade_signal": None,
    }


def _compact_opportunity_report(report: dict[str, Any]) -> dict[str, Any]:
    """Build a compact scan report suitable for mobile browsers and chat."""
    capacity = report.get("paper_account_capacity") or {}
    return {
        "report_type": "compact_opportunity_summary",
        "exchange": report.get("exchange"),
        "quote_currency": report.get("quote_currency"),
        "available_market_count": report.get("available_market_count"),
        "observed_market_count": report.get("observed_market_count"),
        "orderbook_candidate_count": report.get("orderbook_candidate_count"),
        "orderbook_shortlist_count": report.get("orderbook_shortlist_count"),
        "priority_market_symbols": report.get("priority_market_symbols"),
        "usdt_market_context": report.get("usdt_market_context"),
        "technical_analysis_count": report.get("technical_analysis_count"),
        "technical_status_counts": report.get("technical_status_counts"),
        "technical_classification_counts": report.get("technical_classification_counts"),
        "confirmed_multi_timeframe_watch_count": report.get("confirmed_multi_timeframe_watch_count"),
        "paper_account_capacity": {
            key: capacity.get(key)
            for key in (
                "cash_available_toman", "daily_realized_loss_toman",
                "remaining_daily_risk_budget_toman", "current_open_risk_toman",
                "remaining_open_risk_budget_toman", "per_trade_risk_budget_available_toman",
                "max_position_value_toman", "open_position_count",
                "open_position_slots_remaining",
            )
        },
        "filters": report.get("filters"),
        "results": [_compact_opportunity_result(item) for item in report.get("results", [])],
        "trading_mode": "paper",
        "live_trading_enabled": False,
        "message": "گزارش خلاصه موبایلی است؛ تحلیل اصلی ۵ و ۱۵ دقیقه حفظ شده. هیچ سفارش واقعی ارسال نمی‌شود و trade_signal همیشه خالی است.",
    }

class SizingRequest(BaseModel):
    entry: float = Field(gt=0, allow_inf_nan=False)
    stop: float = Field(gt=0, allow_inf_nan=False)
    capital_toman: float = Field(gt=0, allow_inf_nan=False)

@app.get("/health")
def health():
    return {"status": "ok", "mode": settings.trading_mode,
            "live_trading_enabled": False}


@app.get("/paper/health")
def paper_health():
    """Read-only operational health report for the paper-trading workers."""
    return {
        **_paper_health_snapshot(),
        "health_monitor": PAPER_HEALTH_STATE,
    }

@app.get("/risk/limits")
def risk_limits():
    return {
        "mode": settings.trading_mode,
        "max_risk_per_trade_toman": settings.max_risk_per_trade_toman,
        "max_open_risk_toman": settings.max_open_risk_toman,
        "max_daily_loss_toman": settings.max_daily_loss_toman,
        "max_open_positions": settings.max_open_positions,
        "risk_safety_factor": PAPER_RISK_SAFETY_FACTOR,
        "max_position_exposure_percent": PAPER_MAX_POSITION_EXPOSURE_PERCENT,
        "fee_percent_per_side_assumed": PAPER_FEE_PERCENT_PER_SIDE,
        "slippage_buffer_percent_round_trip_assumed": PAPER_SLIPPAGE_BUFFER_PERCENT_ROUND_TRIP,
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
    if any(not all(ch.isalnum() or ch == '_' for ch in item) or len(item) > 24 for item in requested):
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


@app.get("/scan/nobitex/opportunities")
async def scan_nobitex_opportunities(
    quote: str = Query("IRT", description="ارز مظنه: IRT یا USDT"),
    limit: int = Query(40, ge=1, le=40, description="تعداد نمادهایی که از نظر دفتر سفارش غربال می‌شوند؛ پیش‌فرض و حداکثر ۴۰"),
    candle_limit: int = Query(40, ge=1, le=40, description="تعداد نمادهایی که تحلیل دو تایم‌فریم می‌گیرند؛ پیش‌فرض و حداکثر ۴۰"),
    countback: int = Query(120, ge=55, le=300, description="تعداد کندل‌های درخواستی برای هر تایم‌فریم"),
    max_spread_percent: float = Query(0.5, ge=0, le=10),
    min_side_notional: float = Query(0, ge=0),
    fee_percent_per_side: float = Query(0.25, ge=0.01, le=5, description="برآورد محافظه‌کارانه کارمزد هر سمت؛ نرخ واقعی حساب را جایگزین کنید"),
    slippage_buffer_percent: float = Query(0.1, ge=0.01, le=10, description="حاشیه لغزش تخمینی رفت‌وبرگشت؛ صفر مجاز نیست"),
    view: str = Query("full", pattern="^(full|summary)$", description="summary برای خروجی سبک موبایلی؛ full برای جزئیات کامل"),
):
    """Read-only opportunity screening with 5m/15m confirmation; never emits orders."""
    quote = quote.strip().upper()
    if quote not in {"IRT", "USDT"}:
        raise HTTPException(status_code=400, detail="فقط بازارهای IRT و USDT پشتیبانی می‌شوند.")

    try:
        all_books = await get_all_nobitex_orderbooks()
    except NobitexDataError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    round_trip_fee = fee_percent_per_side * 2
    candidates = []
    observed_count = 0
    for symbol, book in all_books.items():
        if not symbol.endswith(quote):
            continue
        item = analyze_orderbook(book)
        if item.get("status") != "observed":
            continue
        observed_count += 1
        depth = float(item.get("min_side_notional_top10") or 0)
        spread = float(item.get("spread_percent") or 0)
        item["estimated_total_cost_percent"] = round(
            spread + round_trip_fee + slippage_buffer_percent, 8
        )
        item["pressure_persistence"] = _record_orderbook_pressure(
            symbol, item.get("orderbook_pressure", "balanced"),
            int(datetime.now(timezone.utc).timestamp()),
        )
        if spread <= max_spread_percent and depth >= min_side_notional:
            candidates.append(item)

    candidates.sort(key=lambda item: (
        not (
            item.get("pressure_persistence", {}).get("persistent_buy_pressure", False)
            if quote == "IRT"
            else (
                item.get("pressure_persistence", {}).get("persistent_buy_pressure", False)
                or item.get("pressure_persistence", {}).get("persistent_sell_pressure", False)
            )
        ),
        item["estimated_total_cost_percent"],
        -float(item.get("min_side_notional_top10") or 0),
    ))
    shortlist = candidates[:limit]
    # USDT/IRT is a first-class opportunity: reserve a slot for it in both
    # capped lists without exceeding the caller's requested limits.
    usdt_market_present = quote == "IRT" and "USDTIRT" in all_books
    usdt_candidate = next((item for item in candidates if item.get("symbol") == "USDTIRT"), None) if quote == "IRT" else None
    if usdt_candidate is not None and usdt_candidate not in shortlist:
        if len(shortlist) >= limit and shortlist:
            shortlist[-1] = usdt_candidate
        else:
            shortlist.append(usdt_candidate)
    technical_targets = shortlist[:candle_limit]
    if usdt_candidate is not None and usdt_candidate not in technical_targets:
        if len(technical_targets) >= candle_limit and technical_targets:
            technical_targets[-1] = usdt_candidate
        else:
            technical_targets.append(usdt_candidate)
    semaphore = asyncio.Semaphore(5)  # At most five public candle-history requests at once.
    timeframe_seconds = {"5": 300, "15": 900, "60": 3600}

    # Each scanner result is an independent alternative against current paper capacity.
    open_positions = list(PAPER_ACCOUNT["positions"].values())
    current_open_risk = sum(float(p.get("planned_loss_toman", 0.0)) for p in open_positions)
    cash_available = max(0.0, float(PAPER_ACCOUNT["cash_toman"]))
    max_position_exposure_percent = 25.0
    max_position_value_toman = cash_available * (max_position_exposure_percent / 100.0)
    remaining_open_risk = max(0.0, float(settings.max_open_risk_toman) - current_open_risk)
    daily_realized_loss = _paper_daily_realized_loss_toman()
    remaining_daily_risk = max(0.0, float(settings.max_daily_loss_toman) - daily_realized_loss - current_open_risk)
    available_risk_budget = min(float(settings.max_risk_per_trade_toman), remaining_open_risk, remaining_daily_risk)
    open_slots_remaining = max(0, int(settings.max_open_positions) - len(open_positions))
    open_symbols = {str(p.get("symbol", "")).upper() for p in open_positions}

    async def fetch_closed_history(symbol: str, resolution: str):
        # Retry transient exchange/network failures twice; malformed candle data is not retried.
        for attempt in range(3):
            try:
                async with semaphore:
                    candles = await get_nobitex_ohlc_history(symbol, resolution, countback)
                break
            except NobitexDataError:
                if attempt >= 2:
                    raise
                await asyncio.sleep(0.25 * (attempt + 1))
        interval = timeframe_seconds[resolution]
        now_ts = int(datetime.now(timezone.utc).timestamp())
        # UDF candle timestamps mark candle open; exclude the still-forming candle.
        closed = [
            candle for candle in candles
            if int(candle.get("time", 0)) + interval <= now_ts
        ]
        closed.sort(key=lambda candle: int(candle["time"]))
        if not closed:
            return [], int(now_ts)
        timestamps = [int(candle["time"]) for candle in closed]
        if any(timestamp % interval != 0 for timestamp in timestamps):
            raise ValueError("زمان شروع یک یا چند کندل با مرز بازه زمانی هم‌تراز نیست.")
        if any(later - earlier != interval for earlier, later in zip(timestamps, timestamps[1:])):
            raise ValueError("بین کندل‌های بسته‌شده فاصله یا پرش زمانی وجود دارد.")
        latest_close_time = timestamps[-1] + interval
        return closed, latest_close_time

    async def inspect_timeframe(symbol: str, resolution: str, candidate_cash: float, best_ask: float,
                                history: tuple[list[dict], int] | Exception, evaluation_time: int):
        try:
            if isinstance(history, ValueError):
                return {
                    "status": "invalid_data",
                    "trade_signal": None,
                    "resolution": resolution,
                    "data_quality_flags": ["invalid_candle_history"],
                    "message": str(history),
                }
            if isinstance(history, NobitexDataError):
                return {
                    "status": "unavailable",
                    "trade_signal": None,
                    "resolution": resolution,
                    "data_quality_flags": ["exchange_fetch_failed"],
                    "message": str(history),
                }
            if isinstance(history, Exception):
                return {
                    "status": "unavailable",
                    "trade_signal": None,
                    "resolution": resolution,
                    "data_quality_flags": ["unexpected_fetch_error"],
                    "message": str(history),
                }
            interval = timeframe_seconds[resolution]
            candles, latest_close_time = history
            freshness = _timeframe_snapshot_freshness(resolution, evaluation_time, latest_close_time)
            if not freshness["is_fresh"]:
                return {
                    "status": "unavailable",
                    "trade_signal": None,
                    "resolution": resolution,
                    "latest_closed_candle_time": latest_close_time,
                    "snapshot_age_seconds": freshness["age_seconds"],
                    "max_snapshot_age_seconds": freshness["max_age_seconds"],
                    "data_quality_flags": ["stale_or_future_snapshot"],
                    "message": (
                        f"آخرین کندل بسته‌شده تایم‌فریم {resolution} دقیقه خارج از محدوده تازگی مجاز است؛ "
                        f"سن داده {freshness['age_seconds']} ثانیه و حد مجاز {freshness['max_age_seconds']} ثانیه است."
                    ),
                }
            if len(candles) < 55:
                return {
                    "status": "insufficient_data",
                    "trade_signal": None,
                    "resolution": resolution,
                    "candle_count": len(candles),
                    "data_quality_flags": ["insufficient_closed_history"],
                    "message": "تاریخچه کندل بسته‌شده برای تحلیل حداقل ۵۵ کندل معتبر نیست.",
                }
            analysis = analyze_candles(
                candles,
                settings.max_risk_per_trade_toman,
                available_cash_toman=candidate_cash,
                available_risk_budget_toman=available_risk_budget,
                entry_price_override=best_ask,
                max_position_value_toman=candidate_cash * (max_position_exposure_percent / 100.0),
                fee_percent_per_side=fee_percent_per_side,
                slippage_buffer_percent=slippage_buffer_percent,
                expected_interval_seconds=interval,
                risk_safety_factor=0.90,
                calculate_position_size=(quote == "IRT"),
            )
            analysis["latest_closed_candle_time"] = latest_close_time
            analysis["snapshot_close_time"] = latest_close_time
            analysis["snapshot_age_seconds"] = freshness["age_seconds"]
            analysis["max_snapshot_age_seconds"] = freshness["max_age_seconds"]
            analysis["resolution"] = resolution
            return analysis
        except NobitexDataError as exc:
            return {
                "status": "unavailable", "trade_signal": None, "resolution": resolution,
                "data_quality_flags": ["exchange_fetch_failed"], "message": str(exc),
            }
        except ValueError as exc:
            return {
                "status": "invalid_data", "trade_signal": None, "resolution": resolution,
                "data_quality_flags": ["invalid_candle_history"], "message": str(exc),
            }

    async def inspect_candidate(item):
        symbol = item["symbol"]
        symbol_already_open = symbol.upper() in open_symbols
        sizing_blocked_reason = (
            "symbol_already_open" if symbol_already_open
            else "maximum_open_positions_reached" if open_slots_remaining <= 0
            else None
        )
        candidate_cash = cash_available if sizing_blocked_reason is None else 0.0
        if quote == "IRT":
            item["position_sizing_context"] = {
                "cash_available_toman": round(cash_available, 2),
                "available_risk_budget_toman": round(available_risk_budget, 2),
                "max_position_exposure_percent": max_position_exposure_percent,
                "max_position_value_toman": round(max_position_value_toman, 2),
                "risk_safety_factor": 0.90,
                "risk_safety_buffer_percent": 10.0,
                "fee_percent_per_side": fee_percent_per_side,
                "slippage_buffer_percent_round_trip": slippage_buffer_percent,
                "entry_price_basis": "best_ask",
                "open_position_count": len(open_positions),
                "open_position_slots_remaining": open_slots_remaining,
                "symbol_already_open": symbol_already_open,
                "sizing_blocked_reason": sizing_blocked_reason,
                "note": "هر نماد یک گزینه مستقل است؛ حجم همه نتایج را نمی‌توان هم‌زمان با کل موجودی اجرا کرد.",
            }
        else:
            item["position_sizing_context"] = {
                "status": "not_applicable",
                "reason": "quote_currency_is_usdt",
                "automatic_paper_entry_enabled": False,
                "note": "بازار USDT فقط برای پایش جهانی است؛ اندازه موقعیت تومانی برای این قیمت‌ها محاسبه نمی‌شود.",
            }
        best_ask = float(item["best_ask"])
        histories = await asyncio.gather(
            fetch_closed_history(symbol, "5"),
            fetch_closed_history(symbol, "15"),
            return_exceptions=True,
        )
        evaluation_time = int(datetime.now(timezone.utc).timestamp())
        five_min, fifteen_min = await asyncio.gather(
            inspect_timeframe(symbol, "5", candidate_cash, best_ask, histories[0], evaluation_time),
            inspect_timeframe(symbol, "15", candidate_cash, best_ask, histories[1], evaluation_time),
        )
        item["technical_analysis"] = {"5m": five_min, "15m": fifteen_min}
        both_analyzed = (five_min.get("status") == "analyzed"
                         and fifteen_min.get("status") == "analyzed")
        timeframe_skew_seconds = (
            abs(int(five_min["latest_closed_candle_time"]) - int(fifteen_min["latest_closed_candle_time"]))
            if both_analyzed else None
        )
        timeframe_alignment_ok = (
            both_analyzed and timeframe_skew_seconds <= MAX_TIMEFRAME_SKEW_SECONDS
        )
        item["timeframe_snapshot_skew_seconds"] = timeframe_skew_seconds
        item["timeframe_alignment_status"] = (
            "within_15m_skew_limit" if timeframe_alignment_ok
            else "excessive_skew" if both_analyzed
            else "one_or_more_timeframes_unavailable"
        )
        directional_preview = None
        if quote == "USDT" and both_analyzed and timeframe_alignment_ok:
            pressure = item.get("orderbook_pressure")
            pressure_history = item.get("pressure_persistence", {})
            persistent_pressure = (
                pressure == "buy_side" and pressure_history.get("persistent_buy_pressure", False)
            ) or (
                pressure == "sell_side" and pressure_history.get("persistent_sell_pressure", False)
            )
            directional_preview = score_directional_opportunity(
                five_min, fifteen_min, pressure,
                float(item.get("estimated_total_cost_percent") or 0.0),
                persistent_pressure,
            )
        preview_direction = directional_preview[3] if directional_preview else None
        price_reference = float(item["best_bid"]) if preview_direction == "SELL" else best_ask
        item["entry_price_reference"] = price_reference
        price_checks = {}
        if both_analyzed:
            for label, analysis in (("5m", five_min), ("15m", fifteen_min)):
                price_checks[label] = check_entry_price_alignment(
                    analysis["last_close"], analysis["atr14"], price_reference
                )
        item["entry_price_reconciliation"] = price_checks
        price_alignment_ok = both_analyzed and all(
            check.get("is_aligned") is True for check in price_checks.values()
        )
        item["entry_price_alignment_status"] = (
            "aligned" if price_alignment_ok
            else "price_divergence" if both_analyzed
            else "not_evaluated"
        )
        if timeframe_alignment_ok and price_alignment_ok:
            if quote == "IRT":
                score, classification, classification_label = score_opportunity(
                    five_min, fifteen_min, item.get("orderbook_pressure"),
                    float(item.get("estimated_total_cost_percent") or 0.0),
                    bool(item.get("pressure_persistence", {}).get("persistent_buy_pressure", False)),
                )
                item["trade_direction"] = "BUY" if classification == "multi_timeframe_watch_long" else None
            else:
                score, classification, classification_label, direction = directional_preview or (
                    None, "no_confirmed_directional_setup", "جهت معتبر تأیید نشد.", None
                )
                item["trade_direction"] = direction
        elif timeframe_alignment_ok and not price_alignment_ok:
            score, classification, classification_label = (
                None, "price_divergence_watch_only",
                "قیمت فروش لحظه‌ای با قیمت بسته‌شدن کندل‌ها بیش از آستانه مجاز فاصله دارد؛ تا همگرایی قیمت فقط پایش شود",
            )
        else:
            score, classification, classification_label = (
                None, "technical_data_unavailable",
                "یکی از تایم‌فریم‌ها قدیمی/نامعتبر است یا فاصله زمانی دو snapshot از حد مجاز بیشتر است؛ امتیاز معتبر صادر نشد",
            )
        item["opportunity_score"] = score
        item["classification"] = classification
        item["classification_label"] = classification_label
        item["trade_signal"] = (
            item.get("trade_direction")
            if quote == "USDT" and classification in ("multi_timeframe_watch_long", "multi_timeframe_watch_short")
            else None
        )
        return item

    usdt_market_context = (
        {
            "symbol": "USDTIRT",
            "status": "not_in_orderbook_candidates" if usdt_market_present else "unavailable",
            "message": (
                "دفتر سفارش تتر موجود است اما از فیلتر اعتبار، فاصله قیمت یا عمق عبور نکرد؛ "
                "تغییر ۲۴ساعته همچنان جداگانه پایش می‌شود و ورود آزمایشی انجام نمی‌شود."
                if usdt_market_present else "بازار USDTIRT در پاسخ دفتر سفارش نوبیتکس موجود نبود."
            ),
        }
        if quote == "IRT"
        else {"symbol": "USDTIRT", "status": "not_applicable", "message": "این گزارش برای بازارهای با مظنه تتر است، نه بازار USDT/IRT."}
    )
    if usdt_market_present:
        try:
            hourly_candles, hourly_close_time = await fetch_closed_history("USDTIRT", "60")
            hourly_freshness = _timeframe_snapshot_freshness(
                "60", int(datetime.now(timezone.utc).timestamp()), hourly_close_time
            )
            if len(hourly_candles) >= 25 and hourly_freshness["is_fresh"]:
                latest_hourly_close = float(hourly_candles[-1]["close"])
                close_24h_ago = float(hourly_candles[-25]["close"])
                if all(math.isfinite(value) and value > 0 for value in (latest_hourly_close, close_24h_ago)):
                    change_toman = latest_hourly_close - close_24h_ago
                    change_percent = (change_toman / close_24h_ago) * 100.0
                    trend_24h = "rising" if change_percent >= 0.2 else "falling" if change_percent <= -0.2 else "sideways"
                    if usdt_candidate is not None:
                        usdt_candidate.update({
                            "price_change_24h_toman": round(change_toman, 2),
                            "price_change_24h_percent": round(change_percent, 4),
                            "trend_24h": trend_24h,
                            "market_momentum_24h_status": "ok",
                        })
                    usdt_market_context = {
                        "symbol": "USDTIRT",
                        "status": "ok",
                        "last_closed_hour_price_toman": round(latest_hourly_close, 2),
                        "price_24h_ago_toman": round(close_24h_ago, 2),
                        "price_change_24h_toman": round(change_toman, 2),
                        "price_change_24h_percent": round(change_percent, 4),
                        "trend_24h": trend_24h,
                        "latest_closed_candle_time": hourly_close_time,
                        "snapshot_age_seconds": hourly_freshness["age_seconds"],
                        "source": "Nobitex closed 1h candles; 24h comparison uses 25 hourly closes including the latest",
                    }
            else:
                usdt_market_context = {
                    "symbol": "USDTIRT", "status": "unavailable",
                    "message": "برای محاسبه تغییر ۲۴ساعته، حداقل ۲۵ کندل یک‌ساعته بسته‌شده و تازه لازم است.",
                    "candle_count": len(hourly_candles),
                    "snapshot_age_seconds": hourly_freshness["age_seconds"],
                }
        except (NobitexDataError, ValueError, TypeError, OverflowError) as exc:
            usdt_market_context = {"symbol": "USDTIRT", "status": "unavailable", "message": str(exc)[:240]}
    await asyncio.gather(*(inspect_candidate(item) for item in technical_targets))
    for item in shortlist:
        if "classification" not in item:
            item["classification"] = "orderbook_shortlist_only"
            item["classification_label"] = "فقط غربال دفتر سفارش؛ تحلیل دو تایم‌فریم انجام نشد"
            item["technical_analysis"] = None
            item["opportunity_score"] = None
        item["trade_signal"] = None

    ranked = sorted(shortlist, key=lambda item: (
        item.get("opportunity_score") is None,
        -(item.get("opportunity_score") or 0),
        not item.get("pressure_persistence", {}).get("persistent_buy_pressure", False),
        item.get("estimated_total_cost_percent", float("inf")),
    ))
    technical_status_counts = {
        "both_timeframes_analyzed": 0,
        "invalid_data": 0,
        "insufficient_data": 0,
        "unavailable": 0,
        "not_analyzed": 0,
    }
    technical_classification_counts: dict[str, int] = {}
    technical_items = [item for item in ranked if item.get("technical_analysis")]
    for item in technical_items:
        analyses = item.get("technical_analysis") or {}
        statuses = [
            (analyses.get("5m") or {}).get("status"),
            (analyses.get("15m") or {}).get("status"),
        ]
        if "invalid_data" in statuses:
            bucket = "invalid_data"
        elif "insufficient_data" in statuses:
            bucket = "insufficient_data"
        elif "unavailable" in statuses:
            bucket = "unavailable"
        elif statuses == ["analyzed", "analyzed"]:
            bucket = "both_timeframes_analyzed"
        else:
            bucket = "not_analyzed"
        technical_status_counts[bucket] += 1
        classification = str(item.get("classification") or "unclassified")
        technical_classification_counts[classification] = (
            technical_classification_counts.get(classification, 0) + 1
        )
    confirmed_count = sum(
        1 for item in ranked if item.get("classification") == "multi_timeframe_watch_long"
    )
    response = {
        "exchange": "nobitex",
        "quote_currency": quote,
        "available_market_count": sum(1 for symbol in all_books if symbol.endswith(quote)),
        "observed_market_count": observed_count,
        "orderbook_candidate_count": len(candidates),
        "orderbook_shortlist_count": len(shortlist),
        "priority_market_symbols": ["USDTIRT"] if quote == "IRT" else [],
        "usdt_market_context": usdt_market_context,
        "technical_analysis_count": len(technical_targets),
        "technical_status_counts": technical_status_counts,
        "technical_classification_counts": technical_classification_counts,
        "technical_status_counts_are_exclusive": True,
        "pressure_history_policy": {
            "window_seconds": PRESSURE_HISTORY_WINDOW_SECONDS,
            "required_consecutive_buy_scans_for_priority": 3,
            "storage": "process_memory",
            "note": "این سابقه با راه‌اندازی مجدد سرویس پاک می‌شود و فقط برای اولویت‌بندی است؛ سیگنال ورود نیست.",
        },
        "timeframes": ["5", "15"],
        "usdt_24h_context_timeframe": "60m",
        "candle_count_requested_per_timeframe": countback,
        "technical_analysis_concurrency_limit": 5,
        "confirmed_multi_timeframe_watch_count": confirmed_count,
        "paper_account_capacity": {
            "cash_available_toman": round(cash_available, 2),
            "daily_realized_loss_toman": round(daily_realized_loss, 2),
            "remaining_daily_risk_budget_toman": round(remaining_daily_risk, 2),
            "current_open_risk_toman": round(current_open_risk, 2),
            "remaining_open_risk_budget_toman": round(remaining_open_risk, 2),
            "per_trade_risk_budget_available_toman": round(available_risk_budget, 2),
            "max_position_exposure_percent": max_position_exposure_percent,
            "max_position_value_toman": round(max_position_value_toman, 2),
            "risk_safety_factor": 0.90,
            "risk_safety_buffer_percent": 10.0,
            "entry_price_basis": "best_ask",
            "fee_percent_per_side": fee_percent_per_side,
            "slippage_buffer_percent_round_trip": slippage_buffer_percent,
            "open_position_count": len(open_positions),
            "open_position_slots_remaining": open_slots_remaining,
            "sizing_basis": "هر نتیجه به‌صورت یک فرصت مستقل و با ظرفیت فعلی حساب محاسبه شده است؛ نتایج قابل جمع‌کردن نیستند.",
        },
        "filters": {
            "max_spread_percent": max_spread_percent,
            "min_side_notional_top10": min_side_notional,
            "fee_percent_per_side": fee_percent_per_side,
            "estimated_round_trip_fee_percent": round(round_trip_fee, 5),
            "slippage_buffer_percent_round_trip": slippage_buffer_percent,
            "max_position_exposure_percent": max_position_exposure_percent,
            "entry_price_basis": "best_ask",
        },
        "ranking_method": "غربال دفتر سفارش با اولویت فشار خرید پایدار در حداقل ۳ اسکن متوالی؛ تحلیل تا ۴۰ نماد در دو تایم‌فریم؛ تلاش مجدد برای خطاهای موقت دریافت کندل؛ تفکیک داده نامعتبر/ناکافی از نبود setup؛ تطبیق قیمت، تازگی کندل، حذف نسبت حجم بیش از ۲۰ برابر و هزینه تخمینی. سابقه فشار خرید فقط در حافظه فرایند است و سیگنال ورود نیست.",
        "risk_safety_factor": 0.90,
        "risk_safety_buffer_percent": 10.0,
        "results": ranked,
        "trading_mode": "paper",
        "live_trading_enabled": False,
        "timeframe_freshness_policy": {"5m_max_age_seconds": 600, "15m_max_age_seconds": 900, "max_snapshot_skew_seconds": MAX_TIMEFRAME_SKEW_SECONDS, "method": "latest_closed_candle_per_timeframe"},
        "message": "به‌صورت پیش‌فرض تا ۴۰ نماد منتخب با دو تایم‌فریم ۵ و ۱۵ دقیقه بررسی می‌شوند؛ درخواست‌های تاریخچه کندل حداکثر ۵تایی هم‌زمان‌اند و خطاهای موقت تا دو بار دوباره امتحان می‌شوند. داده نامعتبر، ناکافی، خطای دریافت و نبود setup جداگانه گزارش می‌شوند. سابقه فشار خرید در حافظه فرایند نگهداری می‌شود و با restart پاک می‌شود. خروجی صرفاً پایش است؛ هیچ سفارش واقعی ارسال نمی‌شود.",
    }
    if view == "summary":
        return _compact_opportunity_report(response)
    return response


@app.get("/scan/binance/opportunities")
async def scan_binance_opportunities(
    limit: int = Query(20, ge=5, le=40, description="تعداد بازارهای برتر USDT برای غربال؛ فقط داده عمومی"),
):
    """Read-only Binance Spot scanner. Results are watch-only; no paper or live orders."""
    logger.warning("paper_binance_universe_started requested_limit=%s", limit)
    try:
        symbols = await asyncio.wait_for(
            get_binance_spot_universe(limit=min(limit * 2, 40)),
            timeout=15.0,
        )
    except (BinanceDataError, asyncio.TimeoutError) as exc:
        logger.exception("paper_binance_universe_failed error=%s", type(exc).__name__)
        raise HTTPException(status_code=502, detail=f"Binance market universe unavailable: {type(exc).__name__}") from exc
    logger.warning("paper_binance_universe_completed symbols=%s", len(symbols))

    semaphore = asyncio.Semaphore(5)
    async def inspect_book(symbol: str):
        async with semaphore:
            book = await get_binance_orderbook(symbol)
        analysis = analyze_orderbook(book)
        if analysis.get("status") != "observed":
            return None
        spread = float(analysis.get("spread_percent") or 0.0)
        analysis["estimated_total_cost_percent"] = round(
            spread + 0.20 + 0.10, 8
        )
        analysis["quote_currency"] = "USDT"
        if symbol == "PAXGUSDT":
            analysis["asset_class"] = "gold_backed_token_proxy"
            analysis["instrument_note"] = "توکن با پشتوانه طلا؛ جایگزین مستقیم قیمت نقدی XAU/USD نیست."
        else:
            analysis["asset_class"] = "crypto_spot"
        return analysis

    book_results = await asyncio.gather(
        *(inspect_book(symbol) for symbol in symbols),
        return_exceptions=True,
    )
    observed = [item for item in book_results if isinstance(item, dict)]
    errors = sum(1 for item in book_results if isinstance(item, Exception))
    logger.warning(
        "paper_binance_orderbooks_completed requested=%s observed=%s errors=%s",
        len(symbols), len(observed), errors,
    )
    candidates = [
        item for item in observed
        if float(item.get("spread_percent") or 999) <= 0.75
    ]
    candidates.sort(key=lambda item: (
        item.get("estimated_total_cost_percent", 999),
        -abs(float(item.get("notional_imbalance") or 0)),
        -float(item.get("min_side_notional_top10") or 0),
    ))
    shortlist = candidates[:min(limit, 20)]
    paxg_candidate = next((item for item in candidates if item.get("symbol") == "PAXGUSDT"), None)
    if paxg_candidate is not None and all(item.get("symbol") != "PAXGUSDT" for item in shortlist):
        shortlist.append(paxg_candidate)
    technical_targets = shortlist[:min(10, len(shortlist))]
    if paxg_candidate is not None and all(item.get("symbol") != "PAXGUSDT" for item in technical_targets):
        technical_targets.append(paxg_candidate)

    async def inspect_technical(item: dict[str, Any]):
        symbol = str(item["symbol"])
        async with semaphore:
            histories = await asyncio.gather(
                get_binance_klines(symbol, "5m", 100),
                get_binance_klines(symbol, "15m", 100),
                return_exceptions=True,
            )
        analyses = {}
        now_ts = int(datetime.now(timezone.utc).timestamp())
        for label, history, interval in (
            ("5m", histories[0], 300),
            ("15m", histories[1], 900),
        ):
            if isinstance(history, Exception):
                analyses[label] = {
                    "status": "unavailable",
                    "trade_signal": None,
                    "message": str(history)[:180],
                }
            elif len(history) < 55:
                analyses[label] = {
                    "status": "insufficient_data",
                    "trade_signal": None,
                    "candle_count": len(history),
                    "message": "کمتر از ۵۵ کندل بسته‌شده معتبر دریافت شد.",
                }
            else:
                latest_close_time = int(history[-1]["time"]) + interval
                snapshot_age = now_ts - latest_close_time
                max_snapshot_age = 600 if interval == 300 else 900
                if snapshot_age < 0 or snapshot_age > max_snapshot_age:
                    analyses[label] = {
                        "status": "unavailable",
                        "trade_signal": None,
                        "latest_closed_candle_time": latest_close_time,
                        "snapshot_age_seconds": snapshot_age,
                        "max_snapshot_age_seconds": max_snapshot_age,
                        "data_quality_flags": ["stale_or_future_snapshot"],
                        "message": "آخرین کندل بسته‌شده بایننس قدیمی یا دارای زمان نامعتبر است.",
                    }
                    continue
                try:
                    analyses[label] = analyze_candles(
                        history,
                        expected_interval_seconds=interval,
                        calculate_position_size=False,
                    )
                    analyses[label]["latest_closed_candle_time"] = latest_close_time
                    analyses[label]["snapshot_age_seconds"] = snapshot_age
                    analyses[label]["max_snapshot_age_seconds"] = max_snapshot_age
                except Exception as exc:
                    analyses[label] = {
                        "status": "invalid_data",
                        "trade_signal": None,
                        "message": str(exc)[:180],
                    }
        item["technical_analysis"] = analyses
        five, fifteen = analyses["5m"], analyses["15m"]
        timeframe_aligned = (
            five.get("status") == "analyzed"
            and fifteen.get("status") == "analyzed"
            and abs(
                int(five.get("latest_closed_candle_time", 0))
                - int(fifteen.get("latest_closed_candle_time", 0))
            ) <= 900
        )
        pressure = item.get("orderbook_pressure")
        pressure_history = _record_orderbook_pressure(
            f"BINANCE:{symbol}", str(pressure or "balanced"),
            int(datetime.now(timezone.utc).timestamp()),
        )
        persistent_pressure = (
            pressure == "buy_side" and pressure_history["persistent_buy_pressure"]
        ) or (
            pressure == "sell_side" and pressure_history["persistent_sell_pressure"]
        )
        item["pressure_persistence"] = pressure_history
        if timeframe_aligned:
            score, classification, label, direction = score_directional_opportunity(
                five, fifteen, pressure,
                float(item.get("estimated_total_cost_percent") or 0.0),
                persistent_pressure,
            )
        else:
            score, classification, label, direction = (
                None, "technical_data_unavailable",
                "داده یکی از تایم‌فریم‌های بسته‌شده برای تأیید معتبر کافی نیست.",
                None,
            )
        item["trade_direction"] = direction
        item["opportunity_score"] = score
        item["classification"] = classification
        item["classification_label"] = label
        item["trade_signal"] = direction if classification in ("multi_timeframe_watch_long", "multi_timeframe_watch_short") else None
        item["automatic_paper_entry_enabled"] = False
        return item

    if technical_targets:
        await asyncio.gather(*(inspect_technical(item) for item in technical_targets))
    logger.warning(
        "paper_binance_technical_completed analyzed=%s buy_watch=%s sell_watch=%s",
        sum(1 for item in shortlist if item.get("technical_analysis") is not None),
        sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_long"),
        sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_short"),
    )
    for item in shortlist:
        if "technical_analysis" not in item:
            item["technical_analysis"] = None
            item["opportunity_score"] = None
            item["classification"] = "orderbook_watch_only"
            item["classification_label"] = "فقط غربال دفتر سفارش؛ تحلیل کندل انجام نشد."
            item["trade_signal"] = None
            item["automatic_paper_entry_enabled"] = False

    shortlist.sort(key=lambda item: (
        item.get("opportunity_score") is None,
        -(item.get("opportunity_score") or 0),
        item.get("estimated_total_cost_percent", 999),
    ))
    return {
        "exchange": "binance",
        "market_type": "spot",
        "quote_currency": "USDT",
        "available_market_count": len(symbols),
        "observed_market_count": len(observed),
        "orderbook_candidate_count": len(candidates),
        "technical_analysis_count": len(technical_targets),
        "confirmed_multi_timeframe_watch_count": sum(
            1 for item in shortlist
            if item.get("classification") in ("multi_timeframe_watch_long", "multi_timeframe_watch_short")
        ),
        "buy_watch_count": sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_long"),
        "sell_watch_count": sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_short"),
        "request_error_count": errors,
        "filters": {
            "max_spread_percent": 0.75,
            "estimated_fee_percent_round_trip": 0.20,
            "estimated_slippage_buffer_percent_round_trip": 0.10,
            "top_markets_ranked_by": "24h_quote_volume",
        },
        "results": shortlist,
        "trading_mode": "watch_only",
        "paper_auto_entry_enabled": False,
        "live_trading_enabled": False,
        "message": "داده عمومی بازار اسپات بایننس؛ تمام نتایج فقط برای پایش هستند. ورود خودکار آزمایشی یا سفارش واقعی از این اتصال انجام نمی‌شود.",
    }


@app.get("/scan/binance/futures/opportunities")
async def scan_binance_futures_opportunities(
    limit: int = Query(10, ge=5, le=20, description="تعداد قراردادهای دائمی USDT برتر"),
):
    """Scan Binance USD-M perpetual futures for symmetric BUY/SELL setups; no exchange orders."""
    symbols = await asyncio.wait_for(get_futures_universe(limit=min(limit * 2, 40)), timeout=15.0)
    semaphore = asyncio.Semaphore(4)
    async def inspect_book(symbol: str):
        async with semaphore:
            book = await get_futures_orderbook(symbol)
        analysis = analyze_orderbook(book)
        if analysis.get("status") != "observed":
            return None
        analysis["estimated_total_cost_percent"] = round(
            float(analysis.get("spread_percent") or 0.0) + 0.10 + 0.10, 8
        )
        analysis["asset_class"] = "crypto_usdt_m_perpetual"
        analysis["short_selling_supported"] = True
        return analysis

    books = await asyncio.gather(*(inspect_book(symbol) for symbol in symbols), return_exceptions=True)
    observed = [item for item in books if isinstance(item, dict)]
    errors = sum(1 for item in books if isinstance(item, Exception))
    candidates = [item for item in observed if float(item.get("spread_percent") or 999) <= 0.50]
    candidates.sort(key=lambda item: (
        item.get("estimated_total_cost_percent", 999),
        -abs(float(item.get("notional_imbalance") or 0)),
    ))
    shortlist = candidates[:min(limit, 10)]

    async def inspect_technical(item: dict[str, Any]):
        symbol = str(item["symbol"])
        async with semaphore:
            histories = await asyncio.gather(
                get_futures_klines(symbol, "5m", 100),
                get_futures_klines(symbol, "15m", 100),
                return_exceptions=True,
            )
        now_ts = int(datetime.now(timezone.utc).timestamp())
        analyses = {}
        for label, history, interval in (("5m", histories[0], 300), ("15m", histories[1], 900)):
            if isinstance(history, Exception):
                analyses[label] = {"status": "unavailable", "message": str(history)[:160]}
                continue
            if len(history) < 55:
                analyses[label] = {"status": "insufficient_data", "candle_count": len(history)}
                continue
            close_time = int(history[-1]["time"]) + interval
            age = now_ts - close_time
            if age < 0 or age > (600 if interval == 300 else 900):
                analyses[label] = {"status": "unavailable", "data_quality_flags": ["stale_or_future_snapshot"]}
                continue
            analyses[label] = analyze_candles(
                history, expected_interval_seconds=interval, calculate_position_size=False
            )
            analyses[label]["latest_closed_candle_time"] = close_time
            analyses[label]["snapshot_age_seconds"] = age
        item["technical_analysis"] = analyses
        five, fifteen = analyses["5m"], analyses["15m"]
        aligned = (
            five.get("status") == "analyzed" and fifteen.get("status") == "analyzed"
            and abs(int(five.get("latest_closed_candle_time", 0)) - int(fifteen.get("latest_closed_candle_time", 0))) <= 900
        )
        pressure = item.get("orderbook_pressure")
        history = _record_orderbook_pressure(
            f"BINANCE_FUTURES:{symbol}", str(pressure or "balanced"), now_ts
        )
        persistent = (
            pressure == "buy_side" and history.get("persistent_buy_pressure")
        ) or (
            pressure == "sell_side" and history.get("persistent_sell_pressure")
        )
        item["pressure_persistence"] = history
        if aligned:
            score, classification, label, direction = score_directional_opportunity(
                five, fifteen, pressure, float(item.get("estimated_total_cost_percent") or 0.0), bool(persistent)
            )
        else:
            score, classification, label, direction = None, "technical_data_unavailable", "داده معتبر دو تایم‌فریم موجود نیست.", None
        item.update({
            "trade_direction": direction,
            "opportunity_score": score,
            "classification": classification,
            "classification_label": label,
            "trade_signal": direction if classification in ("multi_timeframe_watch_long", "multi_timeframe_watch_short") else None,
            "entry_price_reference": item.get("best_ask") if direction == "BUY" else item.get("best_bid"),
            "automatic_paper_entry_enabled": True,
            "live_trading_enabled": False,
        })
        return item

    await asyncio.gather(*(inspect_technical(item) for item in shortlist))
    shortlist.sort(key=lambda item: (item.get("opportunity_score") is None, -(item.get("opportunity_score") or 0)))
    return {
        "exchange": "binance",
        "market_type": "usdt_m_perpetual",
        "quote_currency": "USDT",
        "short_selling_supported": True,
        "available_market_count": len(symbols),
        "observed_market_count": len(observed),
        "orderbook_candidate_count": len(candidates),
        "technical_analysis_count": len(shortlist),
        "buy_watch_count": sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_long"),
        "sell_watch_count": sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_short"),
        "request_error_count": errors,
        "results": shortlist,
        "paper_auto_entry_enabled": _paper_storage_is_durable(),
        "live_trading_enabled": False,
    }


@app.get("/scan/bybit/futures/opportunities")
async def scan_bybit_futures_opportunities(
    limit: int = Query(10, ge=5, le=20, description="تعداد قراردادهای دائمی USDT برتر"),
):
    """Scan public Bybit linear USDT perpetuals for confirmed BUY/SELL setups."""
    symbols = await asyncio.wait_for(get_bybit_futures_universe(limit=min(limit * 2, 40)), timeout=15.0)
    if not symbols:
        raise BybitMarketDataError("Bybit returned no eligible USDT linear perpetuals.")
    semaphore = asyncio.Semaphore(4)
    async def inspect_book(symbol: str):
        async with semaphore:
            book = await get_bybit_futures_orderbook(symbol)
        analysis = analyze_orderbook(book)
        if analysis.get("status") != "observed":
            return None
        analysis["contract_type"] = book.get("contract_type", "linear")
        analysis["contract_size"] = float(book.get("contract_size") or 1.0)
        analysis["estimated_total_cost_percent"] = round(
            float(analysis.get("spread_percent") or 0.0) + 0.10 + 0.10, 8
        )
        analysis["asset_class"] = (
            "gold_backed_token_perpetual" if symbol in ("XAUTUSDT", "PAXGUSDT")
            else "crypto_usdt_perpetual"
        )
        if symbol in ("XAUTUSDT", "PAXGUSDT"):
            analysis["instrument_note"] = "قرارداد آتی توکن با پشتوانه طلا؛ قیمت نقدی اونس XAU/USD نیست."
        analysis["short_selling_supported"] = True
        return analysis

    books = await asyncio.gather(*(inspect_book(symbol) for symbol in symbols), return_exceptions=True)
    observed = [item for item in books if isinstance(item, dict)]
    errors = sum(1 for item in books if isinstance(item, Exception))
    candidates = [item for item in observed if float(item.get("spread_percent") or 999) <= 0.50]
    candidates.sort(key=lambda item: (
        item.get("estimated_total_cost_percent", 999),
        -abs(float(item.get("notional_imbalance") or 0)),
    ))
    shortlist = candidates[:min(limit, 10)]

    async def inspect_technical(item: dict[str, Any]):
        symbol = str(item["symbol"])
        async with semaphore:
            histories = await asyncio.gather(
                get_bybit_futures_klines(symbol, "5m", 100),
                get_bybit_futures_klines(symbol, "15m", 100),
                return_exceptions=True,
            )
        now_ts = int(datetime.now(timezone.utc).timestamp())
        analyses = {}
        for label, history, interval in (("5m", histories[0], 300), ("15m", histories[1], 900)):
            if isinstance(history, Exception):
                analyses[label] = {"status": "unavailable", "message": str(history)[:160]}
                continue
            if len(history) < 55:
                analyses[label] = {"status": "insufficient_data", "candle_count": len(history)}
                continue
            close_time = int(history[-1]["time"]) + interval
            age = now_ts - close_time
            if age < 0 or age > (600 if interval == 300 else 900):
                analyses[label] = {"status": "unavailable", "data_quality_flags": ["stale_or_future_snapshot"]}
                continue
            analyses[label] = analyze_candles(
                history, expected_interval_seconds=interval, calculate_position_size=False
            )
            analyses[label]["latest_closed_candle_time"] = close_time
            analyses[label]["snapshot_age_seconds"] = age
        item["technical_analysis"] = analyses
        five, fifteen = analyses["5m"], analyses["15m"]
        aligned = (
            five.get("status") == "analyzed" and fifteen.get("status") == "analyzed"
            and abs(int(five.get("latest_closed_candle_time", 0)) - int(fifteen.get("latest_closed_candle_time", 0))) <= 900
        )
        pressure = item.get("orderbook_pressure")
        pressure_history = _record_orderbook_pressure(
            f"BYBIT_FUTURES:{symbol}", str(pressure or "balanced"), now_ts
        )
        persistent = (
            pressure == "buy_side" and pressure_history.get("persistent_buy_pressure")
        ) or (
            pressure == "sell_side" and pressure_history.get("persistent_sell_pressure")
        )
        item["pressure_persistence"] = pressure_history
        if aligned:
            score, classification, label, direction = score_directional_opportunity(
                five, fifteen, pressure, float(item.get("estimated_total_cost_percent") or 0.0), bool(persistent)
            )
        else:
            score, classification, label, direction = None, "technical_data_unavailable", "داده معتبر دو تایم‌فریم موجود نیست.", None
        item.update({
            "trade_direction": direction,
            "opportunity_score": score,
            "classification": classification,
            "classification_label": label,
            "trade_signal": direction if classification in ("multi_timeframe_watch_long", "multi_timeframe_watch_short") else None,
            "entry_price_reference": item.get("best_ask") if direction == "BUY" else item.get("best_bid"),
            "automatic_paper_entry_enabled": _paper_storage_is_durable(),
            "live_trading_enabled": False,
        })
        return item

    await asyncio.gather(*(inspect_technical(item) for item in shortlist))
    shortlist.sort(key=lambda item: (item.get("opportunity_score") is None, -(item.get("opportunity_score") or 0)))
    return {
        "exchange": "bybit",
        "market_type": "linear_usdt_perpetual",
        "quote_currency": "USDT",
        "short_selling_supported": True,
        "available_market_count": len(symbols),
        "market_symbols": symbols,
        "observed_market_count": len(observed),
        "orderbook_candidate_count": len(candidates),
        "technical_analysis_count": len(shortlist),
        "buy_watch_count": sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_long"),
        "sell_watch_count": sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_short"),
        "request_error_count": errors,
        "results": shortlist,
        "paper_auto_entry_enabled": _paper_storage_is_durable(),
        "live_trading_enabled": False,
    }


@app.get("/scan/kraken/futures/opportunities")
async def scan_kraken_futures_opportunities(
    limit: int = Query(10, ge=5, le=20, description="تعداد قراردادهای دائمی USD برتر"),
):
    """Scan public Kraken perpetual futures for symmetric BUY/SELL setups."""
    symbols = await asyncio.wait_for(get_kraken_futures_universe(limit=min(limit * 2, 30)), timeout=15.0)
    semaphore = asyncio.Semaphore(4)
    async def inspect_book(symbol: str):
        async with semaphore:
            book = await get_kraken_futures_orderbook(symbol)
import asyncio
import os
import math
import logging
import threading
import time
import hmac
import httpx
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from fastapi import FastAPI, HTTPException, Query, Header, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from .config import settings
from .risk import size_position
from .scanner import analyze_orderbook, analyze_candles, score_opportunity, score_directional_opportunity, analyze_price_action_candles, score_price_action_opportunity, check_entry_price_alignment
from .exchanges.nobitex import get_orderbook as get_nobitex_orderbook, get_all_orderbooks as get_all_nobitex_orderbooks, get_ohlc_history as get_nobitex_ohlc_history, ExchangeDataError as NobitexDataError
from .exchanges.ramzinex import get_pairs as get_ramzinex_pairs, get_orderbook as get_ramzinex_orderbook, ExchangeDataError as RamzinexDataError
from .diagnostics import router as diagnostics_router
from .macro import get_usd_market_context
from .exchanges.binance import get_spot_universe as get_binance_spot_universe, get_orderbook as get_binance_orderbook, get_klines as get_binance_klines, ExchangeDataError as BinanceDataError
from .exchanges.binance_futures import get_futures_universe, get_futures_orderbook, get_futures_klines, get_mark_price as get_binance_futures_mark_price, BinanceFuturesError
from .exchanges.kraken_futures import get_universe as get_kraken_futures_universe, get_orderbook as get_kraken_futures_orderbook, get_candles as get_kraken_futures_candles, get_mark_price as get_kraken_futures_mark_price, KrakenFuturesError
from .exchanges.bybit import get_universe as get_bybit_futures_universe, get_orderbook as get_bybit_futures_orderbook, get_klines as get_bybit_futures_klines, get_mark_price as get_bybit_futures_mark_price, BybitMarketDataError
from .global_paper import new_account as new_global_paper_account, open_position as open_global_position, close_position as close_global_position, mark_position as mark_global_position, account_snapshot as global_account_snapshot
from .exchanges.twelvedata import DEFAULT_FX_SYMBOLS, is_configured as twelvedata_is_configured, get_fx_candles, get_fx_quote, TwelveDataError

logger = logging.getLogger("hamrah_trader.paper")
logger.setLevel(logging.INFO)  # Ensure application scan diagnostics are emitted under Uvicorn.


class UTF8JSONResponse(JSONResponse):
    """JSON response with an explicit UTF-8 charset for clients that mis-detect JSON encoding."""
    media_type = "application/json; charset=utf-8"


app = FastAPI(
    title="Hamrah-trader API",
    version="0.7.0",
    description="Read-only market scanner and paper-trading foundation. No live orders.",
    default_response_class=UTF8JSONResponse,
)

app.include_router(diagnostics_router)


@app.get("/market/macro/usd")
async def usd_market_context():
    """Read-only Tehran free-market USD direction; no exchange orders."""
    return await get_usd_market_context()

# A 5m feed is considered stale after two missed closes; a 15m feed after one.
# Timeframes are evaluated on their own latest CLOSED candle, not forced back
# to an older common timestamp. Confirmation also checks the timestamp skew.
TIMEFRAME_MAX_AGE_INTERVALS = {"5": 2, "15": 1}
MAX_TIMEFRAME_SKEW_SECONDS = 900
PRESSURE_HISTORY_WINDOW_SECONDS = 900
PRESSURE_HISTORY_MAX_SAMPLES = 5
ORDERBOOK_PRESSURE_HISTORY: dict[str, list[dict[str, Any]]] = {}
PAPER_ACCOUNT_LOCK = threading.RLock()
PAPER_RISK_SAFETY_FACTOR = 0.90
PAPER_MAX_POSITION_EXPOSURE_PERCENT = 25.0
PAPER_FEE_PERCENT_PER_SIDE = 0.25
PAPER_SLIPPAGE_BUFFER_PERCENT_ROUND_TRIP = 0.10
PAPER_API_TOKEN = os.getenv("PAPER_API_TOKEN", "").strip()


TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()


async def _send_telegram_alert(message: str) -> bool:
    """Send a short operational alert; never expose credentials in logs or responses."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            response = await client.post(
                url,
                json={"chat_id": TELEGRAM_CHAT_ID, "text": message, "disable_web_page_preview": True},
            )
            response.raise_for_status()
            payload = response.json()
            return bool(payload.get("ok"))
    except (httpx.HTTPError, ValueError):
        return False


def _telegram_notification_status() -> dict[str, Any]:
    configured = bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)
    return {
        "provider": "telegram",
        "configured": configured,
        "bot_token_configured": bool(TELEGRAM_BOT_TOKEN),
        "chat_id_configured": bool(TELEGRAM_CHAT_ID),
        "delivery": "enabled" if configured else "awaiting_render_environment_variables",
        "required_environment_variables": ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"],
        "message": "برای دریافت اعلان فوری، ربات تلگرام باید با BotFather ساخته شود، کاربر باید یک پیام به آن بفرستد و دو متغیر محیطی در Render تنظیم شوند." if not configured else "ارسال اعلان تلگرام پیکربندی شده است.",
    }


def _timestamp_age_seconds(value: Any) -> float | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - parsed.astimezone(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def _paper_health_snapshot() -> dict[str, Any]:
    """Report worker freshness and persistence readiness without mutating trading state."""
    scan_age = _timestamp_age_seconds(PAPER_AUTO_SCAN_STATE.get("last_completed_at"))
    monitor_age = _timestamp_age_seconds(PAPER_MONITOR_STATE.get("last_check_at"))
    scan_task_running = PAPER_AUTO_SCAN_TASK is not None and not PAPER_AUTO_SCAN_TASK.done()
    monitor_task_running = PAPER_MONITOR_TASK is not None and not PAPER_MONITOR_TASK.done()
    scan_fresh_limit = max(PAPER_AUTO_SCAN_INTERVAL_SECONDS * 3, 180)
    monitor_fresh_limit = max(PAPER_MONITOR_INTERVAL_SECONDS * 3, 45)
    scan_fresh = scan_age is not None and scan_age <= scan_fresh_limit
    monitor_fresh = monitor_age is not None and monitor_age <= monitor_fresh_limit
    durable_storage_ready = _paper_storage_is_durable()

    checks = {
        "market_scan_worker_running": scan_task_running,
        "market_scan_recent": scan_fresh,
        "position_monitor_running": monitor_task_running,
        "position_monitor_recent": monitor_fresh,
        "postgres_persistence_configured": durable_storage_ready,
        "telegram_configured": bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID),
        "live_trading_enabled": False,
    }
    issues = []
    if not scan_task_running:
        issues.append("market_scan_worker_stopped")
    if not scan_fresh:
        issues.append("market_scan_stale_or_not_started")
    if not monitor_task_running:
        issues.append("position_monitor_stopped")
    if not monitor_fresh:
        issues.append("position_monitor_stale_or_not_started")
    if PAPER_AUTO_SCAN_STATE.get("last_error"):
        issues.append("last_market_scan_failed")
    if PAPER_MONITOR_STATE.get("last_error"):
        issues.append("last_position_monitor_failed")
    if not durable_storage_ready:
        issues.append("postgres_persistence_not_ready")

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "status": "healthy" if not issues else "degraded",
        "checks": checks,
        "issues": issues,
        "market_scan_age_seconds": round(scan_age, 1) if scan_age is not None else None,
        "market_scan_stale_after_seconds": scan_fresh_limit,
        "position_monitor_age_seconds": round(monitor_age, 1) if monitor_age is not None else None,
        "position_monitor_stale_after_seconds": monitor_fresh_limit,
        "last_market_scan_error": PAPER_AUTO_SCAN_STATE.get("last_error"),
        "last_position_monitor_error": PAPER_MONITOR_STATE.get("last_error"),
        "storage_mode": _storage_description(),
        "notification": _telegram_notification_status(),
        "live_trading_enabled": False,
    }


async def _paper_health_report_loop():
    """Check operational health and send a daily Telegram summary when configured."""
    loop = asyncio.get_running_loop()
    last_daily_report = loop.time()
    last_alerted_status = None
    while True:
        try:
            snapshot = _paper_health_snapshot()
            PAPER_HEALTH_STATE["last_check_at"] = snapshot["generated_at"]
            PAPER_HEALTH_STATE["last_status"] = snapshot["status"]
            PAPER_HEALTH_STATE["checks_count"] += 1

            if snapshot["status"] == "degraded" and last_alerted_status != "degraded":
                message = (
                    "⚠️ وضعیت سلامت همراه‌تریدر: نیازمند بررسی\n"
                    f"موارد: {', '.join(snapshot['issues'])}\n"
                    f"سن آخرین اسکن: {snapshot['market_scan_age_seconds']} ثانیه\n"
                    f"سن آخرین پایش معامله: {snapshot['position_monitor_age_seconds']} ثانیه\n"
                    "حالت معاملات واقعی: خاموش"
                )
                if await _send_telegram_alert(message):
                    PAPER_HEALTH_STATE["last_alert_at"] = datetime.now(timezone.utc).isoformat()
                last_alerted_status = "degraded"
            elif snapshot["status"] == "healthy":
                last_alerted_status = "healthy"

            if loop.time() - last_daily_report >= PAPER_HEALTH_DAILY_REPORT_INTERVAL_SECONDS:
                account = paper_account()
                journal = paper_journal()
                closed = journal.get("trades", [])
                realized = sum(float(item.get("realized_pnl_toman", 0.0)) for item in closed)
                summary = PAPER_AUTO_SCAN_STATE.get("last_scan_summary") or {}
                report = (
                    "📊 گزارش روزانه همراه‌تریدر (Paper)\n"
                    f"وضعیت سلامت: {snapshot['status']}\n"
                    f"تعداد بررسی سلامت: {PAPER_HEALTH_STATE['checks_count']}\n"
                    f"تعداد اسکن ثبت‌شده: {PAPER_AUTO_SCAN_STATE.get('scan_count', 0)}\n"
                    f"بازارهای در دسترس در آخرین اسکن: {summary.get('available_market_count', 'نامشخص')}\n"
                    f"بازارهای مشاهده‌شده: {summary.get('observed_market_count', 'نامشخص')}\n"
                    f"معاملات باز: {account.get('open_position_count', len(account.get('positions', [])))}\n"
                    f"معاملات بسته‌شده: {len(closed)}\n"
                    f"سود/زیان تحقق‌یافته تجمعی: {realized:,.0f} تومان\n"
                    f"موارد نیازمند بررسی: {', '.join(snapshot['issues']) or 'ندارد'}\n"
                    f"ذخیره‌سازی: {snapshot['storage_mode']}\n"
                    "معاملات واقعی: غیرفعال"
                )
                sent = await _send_telegram_alert(report)
                PAPER_HEALTH_STATE["daily_report_delivery"] = "sent" if sent else (
                    "awaiting_telegram_configuration" if not snapshot["checks"]["telegram_configured"] else "send_failed"
                )
                if sent:
                    PAPER_HEALTH_STATE["last_daily_report_at"] = datetime.now(timezone.utc).isoformat()
                last_daily_report = loop.time()
        except Exception as exc:
            # Health reporting must never terminate the trading monitor or scanner.
            PAPER_HEALTH_STATE["last_reporting_error"] = str(exc)[:240]
        await asyncio.sleep(PAPER_HEALTH_CHECK_INTERVAL_SECONDS)


def require_paper_api_token(authorization: str | None = Header(default=None)):
    if not PAPER_API_TOKEN:
        raise HTTPException(
            status_code=503,
            detail="برای فعال‌کردن عملیات تغییردهنده حساب آزمایشی، PAPER_API_TOKEN باید در محیط سرویس تنظیم شود.",
        )
    scheme, separator, supplied_token = (authorization or "").partition(" ")
    if (
        not separator
        or scheme.lower() != "bearer"
        or not hmac.compare_digest(supplied_token, PAPER_API_TOKEN)
    ):
        raise HTTPException(status_code=401, detail="توکن دسترسی حساب آزمایشی معتبر نیست.")



def _record_orderbook_pressure(symbol: str, pressure: str, observed_at: int) -> dict[str, Any]:
    """Track recent order-book pressure in process memory; persistence is intentionally advisory."""
    key = symbol.upper()
    samples = [
        sample for sample in ORDERBOOK_PRESSURE_HISTORY.get(key, [])
        if 0 <= observed_at - int(sample["timestamp"]) <= PRESSURE_HISTORY_WINDOW_SECONDS
    ]
    if samples and int(samples[-1]["timestamp"]) == observed_at:
        samples[-1]["pressure"] = pressure
    else:
        samples.append({"timestamp": observed_at, "pressure": pressure})
    samples = samples[-PRESSURE_HISTORY_MAX_SAMPLES:]
    ORDERBOOK_PRESSURE_HISTORY[key] = samples
    consecutive_buy_scans = 0
    consecutive_sell_scans = 0
    for sample in reversed(samples):
        if sample["pressure"] != "buy_side":
            break
        consecutive_buy_scans += 1
    for sample in reversed(samples):
        if sample["pressure"] != "sell_side":
            break
        consecutive_sell_scans += 1
    return {
        "sample_count": len(samples),
        "buy_side_sample_count": sum(1 for sample in samples if sample["pressure"] == "buy_side"),
        "sell_side_sample_count": sum(1 for sample in samples if sample["pressure"] == "sell_side"),
        "consecutive_buy_scans": consecutive_buy_scans,
        "consecutive_sell_scans": consecutive_sell_scans,
        "persistent_buy_pressure": consecutive_buy_scans >= 3,
        "persistent_sell_pressure": consecutive_sell_scans >= 3,
        "persistent_pressure": consecutive_buy_scans >= 3 or consecutive_sell_scans >= 3,
        "window_seconds": PRESSURE_HISTORY_WINDOW_SECONDS,
        "storage": "process_memory",
    }


def _timeframe_snapshot_freshness(resolution: str, now_ts: int, latest_close_time: int) -> dict:
    interval = {"5": 300, "15": 900, "60": 3600}.get(resolution)
    if interval is None:
        return {"age_seconds": now_ts - latest_close_time, "max_age_seconds": 0, "is_fresh": False}
    age_seconds = now_ts - latest_close_time
    max_age_seconds = interval * (2 if resolution == "60" else TIMEFRAME_MAX_AGE_INTERVALS[resolution])
    return {
        "age_seconds": age_seconds,
        "max_age_seconds": max_age_seconds,
        "is_fresh": 0 <= age_seconds <= max_age_seconds,
    }


def _compact_opportunity_result(item: dict[str, Any]) -> dict[str, Any]:
    """Return a phone-friendly summary without dropping safety-relevant scan outcomes."""
    technical = item.get("technical_analysis") or {}
    compact_timeframes = {}
    for key in ("5m", "15m"):
        frame = technical.get(key)
        if not isinstance(frame, dict):
            compact_timeframes[key] = None
            continue
        compact_timeframes[key] = {
            field: frame.get(field)
            for field in (
                "status", "candle_count", "last_close", "rsi14", "ema20", "ema50",
                "atr14", "volume_ratio_vs_20", "volume_diagnostics", "technical_score", "setup",
                "entry_reference", "suggested_stop_reference",
                "suggested_target_reference", "theoretical_quantity",
                "theoretical_position_value_toman", "theoretical_planned_loss_toman",
                "latest_closed_candle_time", "snapshot_age_seconds",
                "max_snapshot_age_seconds", "resolution", "data_quality_flags", "message",
            )
            if field in frame
        }
    persistence = item.get("pressure_persistence") or {}
    return {
        "symbol": item.get("symbol"),
        "price_change_24h_toman": item.get("price_change_24h_toman"),
        "price_change_24h_percent": item.get("price_change_24h_percent"),
        "trend_24h": item.get("trend_24h"),
        "market_momentum_24h_status": item.get("market_momentum_24h_status"),
        "classification": item.get("classification"),
        "classification_label": item.get("classification_label"),
        "opportunity_score": item.get("opportunity_score"),
        "spread_percent": item.get("spread_percent"),
        "estimated_total_cost_percent": item.get("estimated_total_cost_percent"),
        "min_side_notional_top10": item.get("min_side_notional_top10"),
        "orderbook_imbalance": item.get("orderbook_imbalance"),
        "orderbook_pressure": item.get("orderbook_pressure"),
        "persistent_buy_pressure": persistence.get("persistent_buy_pressure", False),
        "consecutive_buy_scans": persistence.get("consecutive_buy_scans", 0),
        "timeframe_alignment_status": item.get("timeframe_alignment_status"),
        "entry_price_alignment_status": item.get("entry_price_alignment_status"),
        "timeframes": compact_timeframes,
        "trade_signal": None,
    }


def _compact_opportunity_report(report: dict[str, Any]) -> dict[str, Any]:
    """Build a compact scan report suitable for mobile browsers and chat."""
    capacity = report.get("paper_account_capacity") or {}
    return {
        "report_type": "compact_opportunity_summary",
        "exchange": report.get("exchange"),
        "quote_currency": report.get("quote_currency"),
        "available_market_count": report.get("available_market_count"),
        "observed_market_count": report.get("observed_market_count"),
        "orderbook_candidate_count": report.get("orderbook_candidate_count"),
        "orderbook_shortlist_count": report.get("orderbook_shortlist_count"),
        "priority_market_symbols": report.get("priority_market_symbols"),
        "usdt_market_context": report.get("usdt_market_context"),
        "technical_analysis_count": report.get("technical_analysis_count"),
        "technical_status_counts": report.get("technical_status_counts"),
        "technical_classification_counts": report.get("technical_classification_counts"),
        "confirmed_multi_timeframe_watch_count": report.get("confirmed_multi_timeframe_watch_count"),
        "paper_account_capacity": {
            key: capacity.get(key)
            for key in (
                "cash_available_toman", "daily_realized_loss_toman",
                "remaining_daily_risk_budget_toman", "current_open_risk_toman",
                "remaining_open_risk_budget_toman", "per_trade_risk_budget_available_toman",
                "max_position_value_toman", "open_position_count",
                "open_position_slots_remaining",
            )
        },
        "filters": report.get("filters"),
        "results": [_compact_opportunity_result(item) for item in report.get("results", [])],
        "trading_mode": "paper",
        "live_trading_enabled": False,
        "message": "گزارش خلاصه موبایلی است؛ تحلیل اصلی ۵ و ۱۵ دقیقه حفظ شده. هیچ سفارش واقعی ارسال نمی‌شود و trade_signal همیشه خالی است.",
    }

class SizingRequest(BaseModel):
    entry: float = Field(gt=0, allow_inf_nan=False)
    stop: float = Field(gt=0, allow_inf_nan=False)
    capital_toman: float = Field(gt=0, allow_inf_nan=False)

@app.get("/health")
def health():
    return {"status": "ok", "mode": settings.trading_mode,
            "live_trading_enabled": False}


@app.get("/paper/health")
def paper_health():
    """Read-only operational health report for the paper-trading workers."""
    return {
        **_paper_health_snapshot(),
        "health_monitor": PAPER_HEALTH_STATE,
    }

@app.get("/risk/limits")
def risk_limits():
    return {
        "mode": settings.trading_mode,
        "max_risk_per_trade_toman": settings.max_risk_per_trade_toman,
        "max_open_risk_toman": settings.max_open_risk_toman,
        "max_daily_loss_toman": settings.max_daily_loss_toman,
        "max_open_positions": settings.max_open_positions,
        "risk_safety_factor": PAPER_RISK_SAFETY_FACTOR,
        "max_position_exposure_percent": PAPER_MAX_POSITION_EXPOSURE_PERCENT,
        "fee_percent_per_side_assumed": PAPER_FEE_PERCENT_PER_SIDE,
        "slippage_buffer_percent_round_trip_assumed": PAPER_SLIPPAGE_BUFFER_PERCENT_ROUND_TRIP,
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
    if any(not all(ch.isalnum() or ch == '_' for ch in item) or len(item) > 24 for item in requested):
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


@app.get("/scan/nobitex/opportunities")
async def scan_nobitex_opportunities(
    quote: str = Query("IRT", description="ارز مظنه: IRT یا USDT"),
    limit: int = Query(40, ge=1, le=40, description="تعداد نمادهایی که از نظر دفتر سفارش غربال می‌شوند؛ پیش‌فرض و حداکثر ۴۰"),
    candle_limit: int = Query(40, ge=1, le=40, description="تعداد نمادهایی که تحلیل دو تایم‌فریم می‌گیرند؛ پیش‌فرض و حداکثر ۴۰"),
    countback: int = Query(120, ge=55, le=300, description="تعداد کندل‌های درخواستی برای هر تایم‌فریم"),
    max_spread_percent: float = Query(0.5, ge=0, le=10),
    min_side_notional: float = Query(0, ge=0),
    fee_percent_per_side: float = Query(0.25, ge=0.01, le=5, description="برآورد محافظه‌کارانه کارمزد هر سمت؛ نرخ واقعی حساب را جایگزین کنید"),
    slippage_buffer_percent: float = Query(0.1, ge=0.01, le=10, description="حاشیه لغزش تخمینی رفت‌وبرگشت؛ صفر مجاز نیست"),
    view: str = Query("full", pattern="^(full|summary)$", description="summary برای خروجی سبک موبایلی؛ full برای جزئیات کامل"),
):
    """Read-only opportunity screening with 5m/15m confirmation; never emits orders."""
    quote = quote.strip().upper()
    if quote not in {"IRT", "USDT"}:
        raise HTTPException(status_code=400, detail="فقط بازارهای IRT و USDT پشتیبانی می‌شوند.")

    try:
        all_books = await get_all_nobitex_orderbooks()
    except NobitexDataError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    round_trip_fee = fee_percent_per_side * 2
    candidates = []
    observed_count = 0
    for symbol, book in all_books.items():
        if not symbol.endswith(quote):
            continue
        item = analyze_orderbook(book)
        if item.get("status") != "observed":
            continue
        observed_count += 1
        depth = float(item.get("min_side_notional_top10") or 0)
        spread = float(item.get("spread_percent") or 0)
        item["estimated_total_cost_percent"] = round(
            spread + round_trip_fee + slippage_buffer_percent, 8
        )
        item["pressure_persistence"] = _record_orderbook_pressure(
            symbol, item.get("orderbook_pressure", "balanced"),
            int(datetime.now(timezone.utc).timestamp()),
        )
        if spread <= max_spread_percent and depth >= min_side_notional:
            candidates.append(item)

    candidates.sort(key=lambda item: (
        not (
            item.get("pressure_persistence", {}).get("persistent_buy_pressure", False)
            if quote == "IRT"
            else (
                item.get("pressure_persistence", {}).get("persistent_buy_pressure", False)
                or item.get("pressure_persistence", {}).get("persistent_sell_pressure", False)
            )
        ),
        item["estimated_total_cost_percent"],
        -float(item.get("min_side_notional_top10") or 0),
    ))
    shortlist = candidates[:limit]
    # USDT/IRT is a first-class opportunity: reserve a slot for it in both
    # capped lists without exceeding the caller's requested limits.
    usdt_market_present = quote == "IRT" and "USDTIRT" in all_books
    usdt_candidate = next((item for item in candidates if item.get("symbol") == "USDTIRT"), None) if quote == "IRT" else None
    if usdt_candidate is not None and usdt_candidate not in shortlist:
        if len(shortlist) >= limit and shortlist:
            shortlist[-1] = usdt_candidate
        else:
            shortlist.append(usdt_candidate)
    technical_targets = shortlist[:candle_limit]
    if usdt_candidate is not None and usdt_candidate not in technical_targets:
        if len(technical_targets) >= candle_limit and technical_targets:
            technical_targets[-1] = usdt_candidate
        else:
            technical_targets.append(usdt_candidate)
    semaphore = asyncio.Semaphore(5)  # At most five public candle-history requests at once.
    timeframe_seconds = {"5": 300, "15": 900, "60": 3600}

    # Each scanner result is an independent alternative against current paper capacity.
    open_positions = list(PAPER_ACCOUNT["positions"].values())
    current_open_risk = sum(float(p.get("planned_loss_toman", 0.0)) for p in open_positions)
    cash_available = max(0.0, float(PAPER_ACCOUNT["cash_toman"]))
    max_position_exposure_percent = 25.0
    max_position_value_toman = cash_available * (max_position_exposure_percent / 100.0)
    remaining_open_risk = max(0.0, float(settings.max_open_risk_toman) - current_open_risk)
    daily_realized_loss = _paper_daily_realized_loss_toman()
    remaining_daily_risk = max(0.0, float(settings.max_daily_loss_toman) - daily_realized_loss - current_open_risk)
    available_risk_budget = min(float(settings.max_risk_per_trade_toman), remaining_open_risk, remaining_daily_risk)
    open_slots_remaining = max(0, int(settings.max_open_positions) - len(open_positions))
    open_symbols = {str(p.get("symbol", "")).upper() for p in open_positions}

    async def fetch_closed_history(symbol: str, resolution: str):
        # Retry transient exchange/network failures twice; malformed candle data is not retried.
        for attempt in range(3):
            try:
                async with semaphore:
                    candles = await get_nobitex_ohlc_history(symbol, resolution, countback)
                break
            except NobitexDataError:
                if attempt >= 2:
                    raise
                await asyncio.sleep(0.25 * (attempt + 1))
        interval = timeframe_seconds[resolution]
        now_ts = int(datetime.now(timezone.utc).timestamp())
        # UDF candle timestamps mark candle open; exclude the still-forming candle.
        closed = [
            candle for candle in candles
            if int(candle.get("time", 0)) + interval <= now_ts
        ]
        closed.sort(key=lambda candle: int(candle["time"]))
        if not closed:
            return [], int(now_ts)
        timestamps = [int(candle["time"]) for candle in closed]
        if any(timestamp % interval != 0 for timestamp in timestamps):
            raise ValueError("زمان شروع یک یا چند کندل با مرز بازه زمانی هم‌تراز نیست.")
        if any(later - earlier != interval for earlier, later in zip(timestamps, timestamps[1:])):
            raise ValueError("بین کندل‌های بسته‌شده فاصله یا پرش زمانی وجود دارد.")
        latest_close_time = timestamps[-1] + interval
        return closed, latest_close_time

    async def inspect_timeframe(symbol: str, resolution: str, candidate_cash: float, best_ask: float,
                                history: tuple[list[dict], int] | Exception, evaluation_time: int):
        try:
            if isinstance(history, ValueError):
                return {
                    "status": "invalid_data",
                    "trade_signal": None,
                    "resolution": resolution,
                    "data_quality_flags": ["invalid_candle_history"],
                    "message": str(history),
                }
            if isinstance(history, NobitexDataError):
                return {
                    "status": "unavailable",
                    "trade_signal": None,
                    "resolution": resolution,
                    "data_quality_flags": ["exchange_fetch_failed"],
                    "message": str(history),
                }
            if isinstance(history, Exception):
                return {
                    "status": "unavailable",
                    "trade_signal": None,
                    "resolution": resolution,
                    "data_quality_flags": ["unexpected_fetch_error"],
                    "message": str(history),
                }
            interval = timeframe_seconds[resolution]
            candles, latest_close_time = history
            freshness = _timeframe_snapshot_freshness(resolution, evaluation_time, latest_close_time)
            if not freshness["is_fresh"]:
                return {
                    "status": "unavailable",
                    "trade_signal": None,
                    "resolution": resolution,
                    "latest_closed_candle_time": latest_close_time,
                    "snapshot_age_seconds": freshness["age_seconds"],
                    "max_snapshot_age_seconds": freshness["max_age_seconds"],
                    "data_quality_flags": ["stale_or_future_snapshot"],
                    "message": (
                        f"آخرین کندل بسته‌شده تایم‌فریم {resolution} دقیقه خارج از محدوده تازگی مجاز است؛ "
                        f"سن داده {freshness['age_seconds']} ثانیه و حد مجاز {freshness['max_age_seconds']} ثانیه است."
                    ),
                }
            if len(candles) < 55:
                return {
                    "status": "insufficient_data",
                    "trade_signal": None,
                    "resolution": resolution,
                    "candle_count": len(candles),
                    "data_quality_flags": ["insufficient_closed_history"],
                    "message": "تاریخچه کندل بسته‌شده برای تحلیل حداقل ۵۵ کندل معتبر نیست.",
                }
            analysis = analyze_candles(
                candles,
                settings.max_risk_per_trade_toman,
                available_cash_toman=candidate_cash,
                available_risk_budget_toman=available_risk_budget,
                entry_price_override=best_ask,
                max_position_value_toman=candidate_cash * (max_position_exposure_percent / 100.0),
                fee_percent_per_side=fee_percent_per_side,
                slippage_buffer_percent=slippage_buffer_percent,
                expected_interval_seconds=interval,
                risk_safety_factor=0.90,
                calculate_position_size=(quote == "IRT"),
            )
            analysis["latest_closed_candle_time"] = latest_close_time
            analysis["snapshot_close_time"] = latest_close_time
            analysis["snapshot_age_seconds"] = freshness["age_seconds"]
            analysis["max_snapshot_age_seconds"] = freshness["max_age_seconds"]
            analysis["resolution"] = resolution
            return analysis
        except NobitexDataError as exc:
            return {
                "status": "unavailable", "trade_signal": None, "resolution": resolution,
                "data_quality_flags": ["exchange_fetch_failed"], "message": str(exc),
            }
        except ValueError as exc:
            return {
                "status": "invalid_data", "trade_signal": None, "resolution": resolution,
                "data_quality_flags": ["invalid_candle_history"], "message": str(exc),
            }

    async def inspect_candidate(item):
        symbol = item["symbol"]
        symbol_already_open = symbol.upper() in open_symbols
        sizing_blocked_reason = (
            "symbol_already_open" if symbol_already_open
            else "maximum_open_positions_reached" if open_slots_remaining <= 0
            else None
        )
        candidate_cash = cash_available if sizing_blocked_reason is None else 0.0
        if quote == "IRT":
            item["position_sizing_context"] = {
                "cash_available_toman": round(cash_available, 2),
                "available_risk_budget_toman": round(available_risk_budget, 2),
                "max_position_exposure_percent": max_position_exposure_percent,
                "max_position_value_toman": round(max_position_value_toman, 2),
                "risk_safety_factor": 0.90,
                "risk_safety_buffer_percent": 10.0,
                "fee_percent_per_side": fee_percent_per_side,
                "slippage_buffer_percent_round_trip": slippage_buffer_percent,
                "entry_price_basis": "best_ask",
                "open_position_count": len(open_positions),
                "open_position_slots_remaining": open_slots_remaining,
                "symbol_already_open": symbol_already_open,
                "sizing_blocked_reason": sizing_blocked_reason,
                "note": "هر نماد یک گزینه مستقل است؛ حجم همه نتایج را نمی‌توان هم‌زمان با کل موجودی اجرا کرد.",
            }
        else:
            item["position_sizing_context"] = {
                "status": "not_applicable",
                "reason": "quote_currency_is_usdt",
                "automatic_paper_entry_enabled": False,
                "note": "بازار USDT فقط برای پایش جهانی است؛ اندازه موقعیت تومانی برای این قیمت‌ها محاسبه نمی‌شود.",
            }
        best_ask = float(item["best_ask"])
        histories = await asyncio.gather(
            fetch_closed_history(symbol, "5"),
            fetch_closed_history(symbol, "15"),
            return_exceptions=True,
        )
        evaluation_time = int(datetime.now(timezone.utc).timestamp())
        five_min, fifteen_min = await asyncio.gather(
            inspect_timeframe(symbol, "5", candidate_cash, best_ask, histories[0], evaluation_time),
            inspect_timeframe(symbol, "15", candidate_cash, best_ask, histories[1], evaluation_time),
        )
        item["technical_analysis"] = {"5m": five_min, "15m": fifteen_min}
        both_analyzed = (five_min.get("status") == "analyzed"
                         and fifteen_min.get("status") == "analyzed")
        timeframe_skew_seconds = (
            abs(int(five_min["latest_closed_candle_time"]) - int(fifteen_min["latest_closed_candle_time"]))
            if both_analyzed else None
        )
        timeframe_alignment_ok = (
            both_analyzed and timeframe_skew_seconds <= MAX_TIMEFRAME_SKEW_SECONDS
        )
        item["timeframe_snapshot_skew_seconds"] = timeframe_skew_seconds
        item["timeframe_alignment_status"] = (
            "within_15m_skew_limit" if timeframe_alignment_ok
            else "excessive_skew" if both_analyzed
            else "one_or_more_timeframes_unavailable"
        )
        directional_preview = None
        if quote == "USDT" and both_analyzed and timeframe_alignment_ok:
            pressure = item.get("orderbook_pressure")
            pressure_history = item.get("pressure_persistence", {})
            persistent_pressure = (
                pressure == "buy_side" and pressure_history.get("persistent_buy_pressure", False)
            ) or (
                pressure == "sell_side" and pressure_history.get("persistent_sell_pressure", False)
            )
            directional_preview = score_directional_opportunity(
                five_min, fifteen_min, pressure,
                float(item.get("estimated_total_cost_percent") or 0.0),
                persistent_pressure,
            )
        preview_direction = directional_preview[3] if directional_preview else None
        price_reference = float(item["best_bid"]) if preview_direction == "SELL" else best_ask
        item["entry_price_reference"] = price_reference
        price_checks = {}
        if both_analyzed:
            for label, analysis in (("5m", five_min), ("15m", fifteen_min)):
                price_checks[label] = check_entry_price_alignment(
                    analysis["last_close"], analysis["atr14"], price_reference
                )
        item["entry_price_reconciliation"] = price_checks
        price_alignment_ok = both_analyzed and all(
            check.get("is_aligned") is True for check in price_checks.values()
        )
        item["entry_price_alignment_status"] = (
            "aligned" if price_alignment_ok
            else "price_divergence" if both_analyzed
            else "not_evaluated"
        )
        if timeframe_alignment_ok and price_alignment_ok:
            if quote == "IRT":
                score, classification, classification_label = score_opportunity(
                    five_min, fifteen_min, item.get("orderbook_pressure"),
                    float(item.get("estimated_total_cost_percent") or 0.0),
                    bool(item.get("pressure_persistence", {}).get("persistent_buy_pressure", False)),
                )
                item["trade_direction"] = "BUY" if classification == "multi_timeframe_watch_long" else None
            else:
                score, classification, classification_label, direction = directional_preview or (
                    None, "no_confirmed_directional_setup", "جهت معتبر تأیید نشد.", None
                )
                item["trade_direction"] = direction
        elif timeframe_alignment_ok and not price_alignment_ok:
            score, classification, classification_label = (
                None, "price_divergence_watch_only",
                "قیمت فروش لحظه‌ای با قیمت بسته‌شدن کندل‌ها بیش از آستانه مجاز فاصله دارد؛ تا همگرایی قیمت فقط پایش شود",
            )
        else:
            score, classification, classification_label = (
                None, "technical_data_unavailable",
                "یکی از تایم‌فریم‌ها قدیمی/نامعتبر است یا فاصله زمانی دو snapshot از حد مجاز بیشتر است؛ امتیاز معتبر صادر نشد",
            )
        item["opportunity_score"] = score
        item["classification"] = classification
        item["classification_label"] = classification_label
        item["trade_signal"] = (
            item.get("trade_direction")
            if quote == "USDT" and classification in ("multi_timeframe_watch_long", "multi_timeframe_watch_short")
            else None
        )
        return item

    usdt_market_context = (
        {
            "symbol": "USDTIRT",
            "status": "not_in_orderbook_candidates" if usdt_market_present else "unavailable",
            "message": (
                "دفتر سفارش تتر موجود است اما از فیلتر اعتبار، فاصله قیمت یا عمق عبور نکرد؛ "
                "تغییر ۲۴ساعته همچنان جداگانه پایش می‌شود و ورود آزمایشی انجام نمی‌شود."
                if usdt_market_present else "بازار USDTIRT در پاسخ دفتر سفارش نوبیتکس موجود نبود."
            ),
        }
        if quote == "IRT"
        else {"symbol": "USDTIRT", "status": "not_applicable", "message": "این گزارش برای بازارهای با مظنه تتر است، نه بازار USDT/IRT."}
    )
    if usdt_market_present:
        try:
            hourly_candles, hourly_close_time = await fetch_closed_history("USDTIRT", "60")
            hourly_freshness = _timeframe_snapshot_freshness(
                "60", int(datetime.now(timezone.utc).timestamp()), hourly_close_time
            )
            if len(hourly_candles) >= 25 and hourly_freshness["is_fresh"]:
                latest_hourly_close = float(hourly_candles[-1]["close"])
                close_24h_ago = float(hourly_candles[-25]["close"])
                if all(math.isfinite(value) and value > 0 for value in (latest_hourly_close, close_24h_ago)):
                    change_toman = latest_hourly_close - close_24h_ago
                    change_percent = (change_toman / close_24h_ago) * 100.0
                    trend_24h = "rising" if change_percent >= 0.2 else "falling" if change_percent <= -0.2 else "sideways"
                    if usdt_candidate is not None:
                        usdt_candidate.update({
                            "price_change_24h_toman": round(change_toman, 2),
                            "price_change_24h_percent": round(change_percent, 4),
                            "trend_24h": trend_24h,
                            "market_momentum_24h_status": "ok",
                        })
                    usdt_market_context = {
                        "symbol": "USDTIRT",
                        "status": "ok",
                        "last_closed_hour_price_toman": round(latest_hourly_close, 2),
                        "price_24h_ago_toman": round(close_24h_ago, 2),
                        "price_change_24h_toman": round(change_toman, 2),
                        "price_change_24h_percent": round(change_percent, 4),
                        "trend_24h": trend_24h,
                        "latest_closed_candle_time": hourly_close_time,
                        "snapshot_age_seconds": hourly_freshness["age_seconds"],
                        "source": "Nobitex closed 1h candles; 24h comparison uses 25 hourly closes including the latest",
                    }
            else:
                usdt_market_context = {
                    "symbol": "USDTIRT", "status": "unavailable",
                    "message": "برای محاسبه تغییر ۲۴ساعته، حداقل ۲۵ کندل یک‌ساعته بسته‌شده و تازه لازم است.",
                    "candle_count": len(hourly_candles),
                    "snapshot_age_seconds": hourly_freshness["age_seconds"],
                }
        except (NobitexDataError, ValueError, TypeError, OverflowError) as exc:
            usdt_market_context = {"symbol": "USDTIRT", "status": "unavailable", "message": str(exc)[:240]}
    await asyncio.gather(*(inspect_candidate(item) for item in technical_targets))
    for item in shortlist:
        if "classification" not in item:
            item["classification"] = "orderbook_shortlist_only"
            item["classification_label"] = "فقط غربال دفتر سفارش؛ تحلیل دو تایم‌فریم انجام نشد"
            item["technical_analysis"] = None
            item["opportunity_score"] = None
        item["trade_signal"] = None

    ranked = sorted(shortlist, key=lambda item: (
        item.get("opportunity_score") is None,
        -(item.get("opportunity_score") or 0),
        not item.get("pressure_persistence", {}).get("persistent_buy_pressure", False),
        item.get("estimated_total_cost_percent", float("inf")),
    ))
    technical_status_counts = {
        "both_timeframes_analyzed": 0,
        "invalid_data": 0,
        "insufficient_data": 0,
        "unavailable": 0,
        "not_analyzed": 0,
    }
    technical_classification_counts: dict[str, int] = {}
    technical_items = [item for item in ranked if item.get("technical_analysis")]
    for item in technical_items:
        analyses = item.get("technical_analysis") or {}
        statuses = [
            (analyses.get("5m") or {}).get("status"),
            (analyses.get("15m") or {}).get("status"),
        ]
        if "invalid_data" in statuses:
            bucket = "invalid_data"
        elif "insufficient_data" in statuses:
            bucket = "insufficient_data"
        elif "unavailable" in statuses:
            bucket = "unavailable"
        elif statuses == ["analyzed", "analyzed"]:
            bucket = "both_timeframes_analyzed"
        else:
            bucket = "not_analyzed"
        technical_status_counts[bucket] += 1
        classification = str(item.get("classification") or "unclassified")
        technical_classification_counts[classification] = (
            technical_classification_counts.get(classification, 0) + 1
        )
    confirmed_count = sum(
        1 for item in ranked if item.get("classification") == "multi_timeframe_watch_long"
    )
    response = {
        "exchange": "nobitex",
        "quote_currency": quote,
        "available_market_count": sum(1 for symbol in all_books if symbol.endswith(quote)),
        "observed_market_count": observed_count,
        "orderbook_candidate_count": len(candidates),
        "orderbook_shortlist_count": len(shortlist),
        "priority_market_symbols": ["USDTIRT"] if quote == "IRT" else [],
        "usdt_market_context": usdt_market_context,
        "technical_analysis_count": len(technical_targets),
        "technical_status_counts": technical_status_counts,
        "technical_classification_counts": technical_classification_counts,
        "technical_status_counts_are_exclusive": True,
        "pressure_history_policy": {
            "window_seconds": PRESSURE_HISTORY_WINDOW_SECONDS,
            "required_consecutive_buy_scans_for_priority": 3,
            "storage": "process_memory",
            "note": "این سابقه با راه‌اندازی مجدد سرویس پاک می‌شود و فقط برای اولویت‌بندی است؛ سیگنال ورود نیست.",
        },
        "timeframes": ["5", "15"],
        "usdt_24h_context_timeframe": "60m",
        "candle_count_requested_per_timeframe": countback,
        "technical_analysis_concurrency_limit": 5,
        "confirmed_multi_timeframe_watch_count": confirmed_count,
        "paper_account_capacity": {
            "cash_available_toman": round(cash_available, 2),
            "daily_realized_loss_toman": round(daily_realized_loss, 2),
            "remaining_daily_risk_budget_toman": round(remaining_daily_risk, 2),
            "current_open_risk_toman": round(current_open_risk, 2),
            "remaining_open_risk_budget_toman": round(remaining_open_risk, 2),
            "per_trade_risk_budget_available_toman": round(available_risk_budget, 2),
            "max_position_exposure_percent": max_position_exposure_percent,
            "max_position_value_toman": round(max_position_value_toman, 2),
            "risk_safety_factor": 0.90,
            "risk_safety_buffer_percent": 10.0,
            "entry_price_basis": "best_ask",
            "fee_percent_per_side": fee_percent_per_side,
            "slippage_buffer_percent_round_trip": slippage_buffer_percent,
            "open_position_count": len(open_positions),
            "open_position_slots_remaining": open_slots_remaining,
            "sizing_basis": "هر نتیجه به‌صورت یک فرصت مستقل و با ظرفیت فعلی حساب محاسبه شده است؛ نتایج قابل جمع‌کردن نیستند.",
        },
        "filters": {
            "max_spread_percent": max_spread_percent,
            "min_side_notional_top10": min_side_notional,
            "fee_percent_per_side": fee_percent_per_side,
            "estimated_round_trip_fee_percent": round(round_trip_fee, 5),
            "slippage_buffer_percent_round_trip": slippage_buffer_percent,
            "max_position_exposure_percent": max_position_exposure_percent,
            "entry_price_basis": "best_ask",
        },
        "ranking_method": "غربال دفتر سفارش با اولویت فشار خرید پایدار در حداقل ۳ اسکن متوالی؛ تحلیل تا ۴۰ نماد در دو تایم‌فریم؛ تلاش مجدد برای خطاهای موقت دریافت کندل؛ تفکیک داده نامعتبر/ناکافی از نبود setup؛ تطبیق قیمت، تازگی کندل، حذف نسبت حجم بیش از ۲۰ برابر و هزینه تخمینی. سابقه فشار خرید فقط در حافظه فرایند است و سیگنال ورود نیست.",
        "risk_safety_factor": 0.90,
        "risk_safety_buffer_percent": 10.0,
        "results": ranked,
        "trading_mode": "paper",
        "live_trading_enabled": False,
        "timeframe_freshness_policy": {"5m_max_age_seconds": 600, "15m_max_age_seconds": 900, "max_snapshot_skew_seconds": MAX_TIMEFRAME_SKEW_SECONDS, "method": "latest_closed_candle_per_timeframe"},
        "message": "به‌صورت پیش‌فرض تا ۴۰ نماد منتخب با دو تایم‌فریم ۵ و ۱۵ دقیقه بررسی می‌شوند؛ درخواست‌های تاریخچه کندل حداکثر ۵تایی هم‌زمان‌اند و خطاهای موقت تا دو بار دوباره امتحان می‌شوند. داده نامعتبر، ناکافی، خطای دریافت و نبود setup جداگانه گزارش می‌شوند. سابقه فشار خرید در حافظه فرایند نگهداری می‌شود و با restart پاک می‌شود. خروجی صرفاً پایش است؛ هیچ سفارش واقعی ارسال نمی‌شود.",
    }
    if view == "summary":
        return _compact_opportunity_report(response)
    return response


@app.get("/scan/binance/opportunities")
async def scan_binance_opportunities(
    limit: int = Query(20, ge=5, le=40, description="تعداد بازارهای برتر USDT برای غربال؛ فقط داده عمومی"),
):
    """Read-only Binance Spot scanner. Results are watch-only; no paper or live orders."""
    logger.warning("paper_binance_universe_started requested_limit=%s", limit)
    try:
        symbols = await asyncio.wait_for(
            get_binance_spot_universe(limit=min(limit * 2, 40)),
            timeout=15.0,
        )
    except (BinanceDataError, asyncio.TimeoutError) as exc:
        logger.exception("paper_binance_universe_failed error=%s", type(exc).__name__)
        raise HTTPException(status_code=502, detail=f"Binance market universe unavailable: {type(exc).__name__}") from exc
    logger.warning("paper_binance_universe_completed symbols=%s", len(symbols))

    semaphore = asyncio.Semaphore(5)
    async def inspect_book(symbol: str):
        async with semaphore:
            book = await get_binance_orderbook(symbol)
        analysis = analyze_orderbook(book)
        analysis["contract_type"] = book.get("contract_type", "linear")
        analysis["contract_size"] = float(book.get("contract_size") or 1.0)
        if analysis.get("status") != "observed":
            return None
        spread = float(analysis.get("spread_percent") or 0.0)
        analysis["estimated_total_cost_percent"] = round(
            spread + 0.20 + 0.10, 8
        )
        analysis["quote_currency"] = "USDT"
        if symbol == "PAXGUSDT":
            analysis["asset_class"] = "gold_backed_token_proxy"
            analysis["instrument_note"] = "توکن با پشتوانه طلا؛ جایگزین مستقیم قیمت نقدی XAU/USD نیست."
        else:
            analysis["asset_class"] = "crypto_spot"
        return analysis

    book_results = await asyncio.gather(
        *(inspect_book(symbol) for symbol in symbols),
        return_exceptions=True,
    )
    observed = [item for item in book_results if isinstance(item, dict)]
    errors = sum(1 for item in book_results if isinstance(item, Exception))
    logger.warning(
        "paper_binance_orderbooks_completed requested=%s observed=%s errors=%s",
        len(symbols), len(observed), errors,
    )
    candidates = [
        item for item in observed
        if float(item.get("spread_percent") or 999) <= 0.75
    ]
    candidates.sort(key=lambda item: (
        item.get("estimated_total_cost_percent", 999),
        -abs(float(item.get("notional_imbalance") or 0)),
        -float(item.get("min_side_notional_top10") or 0),
    ))
    shortlist = candidates[:min(limit, 20)]
    paxg_candidate = next((item for item in candidates if item.get("symbol") == "PAXGUSDT"), None)
    if paxg_candidate is not None and all(item.get("symbol") != "PAXGUSDT" for item in shortlist):
        shortlist.append(paxg_candidate)
    technical_targets = shortlist[:min(10, len(shortlist))]
    if paxg_candidate is not None and all(item.get("symbol") != "PAXGUSDT" for item in technical_targets):
        technical_targets.append(paxg_candidate)

    async def inspect_technical(item: dict[str, Any]):
        symbol = str(item["symbol"])
        async with semaphore:
            histories = await asyncio.gather(
                get_binance_klines(symbol, "5m", 100),
                get_binance_klines(symbol, "15m", 100),
                return_exceptions=True,
            )
        analyses = {}
        now_ts = int(datetime.now(timezone.utc).timestamp())
        for label, history, interval in (
            ("5m", histories[0], 300),
            ("15m", histories[1], 900),
        ):
            if isinstance(history, Exception):
                analyses[label] = {
                    "status": "unavailable",
                    "trade_signal": None,
                    "message": str(history)[:180],
                }
            elif len(history) < 55:
                analyses[label] = {
                    "status": "insufficient_data",
                    "trade_signal": None,
                    "candle_count": len(history),
                    "message": "کمتر از ۵۵ کندل بسته‌شده معتبر دریافت شد.",
                }
            else:
                latest_close_time = int(history[-1]["time"]) + interval
                snapshot_age = now_ts - latest_close_time
                max_snapshot_age = 600 if interval == 300 else 900
                if snapshot_age < 0 or snapshot_age > max_snapshot_age:
                    analyses[label] = {
                        "status": "unavailable",
                        "trade_signal": None,
                        "latest_closed_candle_time": latest_close_time,
                        "snapshot_age_seconds": snapshot_age,
                        "max_snapshot_age_seconds": max_snapshot_age,
                        "data_quality_flags": ["stale_or_future_snapshot"],
                        "message": "آخرین کندل بسته‌شده بایننس قدیمی یا دارای زمان نامعتبر است.",
                    }
                    continue
                try:
                    analyses[label] = analyze_candles(
                        history,
                        expected_interval_seconds=interval,
                        calculate_position_size=False,
                    )
                    analyses[label]["latest_closed_candle_time"] = latest_close_time
                    analyses[label]["snapshot_age_seconds"] = snapshot_age
                    analyses[label]["max_snapshot_age_seconds"] = max_snapshot_age
                except Exception as exc:
                    analyses[label] = {
                        "status": "invalid_data",
                        "trade_signal": None,
                        "message": str(exc)[:180],
                    }
        item["technical_analysis"] = analyses
        five, fifteen = analyses["5m"], analyses["15m"]
        timeframe_aligned = (
            five.get("status") == "analyzed"
            and fifteen.get("status") == "analyzed"
            and abs(
                int(five.get("latest_closed_candle_time", 0))
                - int(fifteen.get("latest_closed_candle_time", 0))
            ) <= 900
        )
        pressure = item.get("orderbook_pressure")
        pressure_history = _record_orderbook_pressure(
            f"BINANCE:{symbol}", str(pressure or "balanced"),
            int(datetime.now(timezone.utc).timestamp()),
        )
        persistent_pressure = (
            pressure == "buy_side" and pressure_history["persistent_buy_pressure"]
        ) or (
            pressure == "sell_side" and pressure_history["persistent_sell_pressure"]
        )
        item["pressure_persistence"] = pressure_history
        if timeframe_aligned:
            score, classification, label, direction = score_directional_opportunity(
                five, fifteen, pressure,
                float(item.get("estimated_total_cost_percent") or 0.0),
                persistent_pressure,
            )
        else:
            score, classification, label, direction = (
                None, "technical_data_unavailable",
                "داده یکی از تایم‌فریم‌های بسته‌شده برای تأیید معتبر کافی نیست.",
                None,
            )
        item["trade_direction"] = direction
        item["opportunity_score"] = score
        item["classification"] = classification
        item["classification_label"] = label
        item["trade_signal"] = direction if classification in ("multi_timeframe_watch_long", "multi_timeframe_watch_short") else None
        item["automatic_paper_entry_enabled"] = False
        return item

    if technical_targets:
        await asyncio.gather(*(inspect_technical(item) for item in technical_targets))
    logger.warning(
        "paper_binance_technical_completed analyzed=%s buy_watch=%s sell_watch=%s",
        sum(1 for item in shortlist if item.get("technical_analysis") is not None),
        sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_long"),
        sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_short"),
    )
    for item in shortlist:
        if "technical_analysis" not in item:
            item["technical_analysis"] = None
            item["opportunity_score"] = None
            item["classification"] = "orderbook_watch_only"
            item["classification_label"] = "فقط غربال دفتر سفارش؛ تحلیل کندل انجام نشد."
            item["trade_signal"] = None
            item["automatic_paper_entry_enabled"] = False

    shortlist.sort(key=lambda item: (
        item.get("opportunity_score") is None,
        -(item.get("opportunity_score") or 0),
        item.get("estimated_total_cost_percent", 999),
    ))
    return {
        "exchange": "binance",
        "market_type": "spot",
        "quote_currency": "USDT",
        "available_market_count": len(symbols),
        "observed_market_count": len(observed),
        "orderbook_candidate_count": len(candidates),
        "technical_analysis_count": len(technical_targets),
        "confirmed_multi_timeframe_watch_count": sum(
            1 for item in shortlist
            if item.get("classification") in ("multi_timeframe_watch_long", "multi_timeframe_watch_short")
        ),
        "buy_watch_count": sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_long"),
        "sell_watch_count": sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_short"),
        "request_error_count": errors,
        "filters": {
            "max_spread_percent": 0.75,
            "estimated_fee_percent_round_trip": 0.20,
            "estimated_slippage_buffer_percent_round_trip": 0.10,
            "top_markets_ranked_by": "24h_quote_volume",
        },
        "results": shortlist,
        "trading_mode": "watch_only",
        "paper_auto_entry_enabled": False,
        "live_trading_enabled": False,
        "message": "داده عمومی بازار اسپات بایننس؛ تمام نتایج فقط برای پایش هستند. ورود خودکار آزمایشی یا سفارش واقعی از این اتصال انجام نمی‌شود.",
    }


@app.get("/scan/binance/futures/opportunities")
async def scan_binance_futures_opportunities(
    limit: int = Query(10, ge=5, le=20, description="تعداد قراردادهای دائمی USDT برتر"),
):
    """Scan Binance USD-M perpetual futures for symmetric BUY/SELL setups; no exchange orders."""
    symbols = await asyncio.wait_for(get_futures_universe(limit=min(limit * 2, 40)), timeout=15.0)
    semaphore = asyncio.Semaphore(4)
    async def inspect_book(symbol: str):
        async with semaphore:
            book = await get_futures_orderbook(symbol)
        analysis = analyze_orderbook(book)
        if analysis.get("status") != "observed":
            return None
        analysis["estimated_total_cost_percent"] = round(
            float(analysis.get("spread_percent") or 0.0) + 0.10 + 0.10, 8
        )
        analysis["asset_class"] = "crypto_usdt_m_perpetual"
        analysis["short_selling_supported"] = True
        return analysis

    books = await asyncio.gather(*(inspect_book(symbol) for symbol in symbols), return_exceptions=True)
    observed = [item for item in books if isinstance(item, dict)]
    errors = sum(1 for item in books if isinstance(item, Exception))
    candidates = [item for item in observed if float(item.get("spread_percent") or 999) <= 0.50]
    candidates.sort(key=lambda item: (
        item.get("estimated_total_cost_percent", 999),
        -abs(float(item.get("notional_imbalance") or 0)),
    ))
    shortlist = candidates[:min(limit, 10)]

    async def inspect_technical(item: dict[str, Any]):
        symbol = str(item["symbol"])
        async with semaphore:
            histories = await asyncio.gather(
                get_futures_klines(symbol, "5m", 100),
                get_futures_klines(symbol, "15m", 100),
                return_exceptions=True,
            )
        now_ts = int(datetime.now(timezone.utc).timestamp())
        analyses = {}
        for label, history, interval in (("5m", histories[0], 300), ("15m", histories[1], 900)):
            if isinstance(history, Exception):
                analyses[label] = {"status": "unavailable", "message": str(history)[:160]}
                continue
            if len(history) < 55:
                analyses[label] = {"status": "insufficient_data", "candle_count": len(history)}
                continue
            close_time = int(history[-1]["time"]) + interval
            age = now_ts - close_time
            if age < 0 or age > (600 if interval == 300 else 900):
                analyses[label] = {"status": "unavailable", "data_quality_flags": ["stale_or_future_snapshot"]}
                continue
            analyses[label] = analyze_candles(
                history, expected_interval_seconds=interval, calculate_position_size=False
            )
            analyses[label]["latest_closed_candle_time"] = close_time
            analyses[label]["snapshot_age_seconds"] = age
        item["technical_analysis"] = analyses
        five, fifteen = analyses["5m"], analyses["15m"]
        aligned = (
            five.get("status") == "analyzed" and fifteen.get("status") == "analyzed"
            and abs(int(five.get("latest_closed_candle_time", 0)) - int(fifteen.get("latest_closed_candle_time", 0))) <= 900
        )
        pressure = item.get("orderbook_pressure")
        history = _record_orderbook_pressure(
            f"BINANCE_FUTURES:{symbol}", str(pressure or "balanced"), now_ts
        )
        persistent = (
            pressure == "buy_side" and history.get("persistent_buy_pressure")
        ) or (
            pressure == "sell_side" and history.get("persistent_sell_pressure")
        )
        item["pressure_persistence"] = history
        if aligned:
            score, classification, label, direction = score_directional_opportunity(
                five, fifteen, pressure, float(item.get("estimated_total_cost_percent") or 0.0), bool(persistent)
            )
        else:
            score, classification, label, direction = None, "technical_data_unavailable", "داده معتبر دو تایم‌فریم موجود نیست.", None
        item.update({
            "trade_direction": direction,
            "opportunity_score": score,
            "classification": classification,
            "classification_label": label,
            "trade_signal": direction if classification in ("multi_timeframe_watch_long", "multi_timeframe_watch_short") else None,
            "entry_price_reference": item.get("best_ask") if direction == "BUY" else item.get("best_bid"),
            "automatic_paper_entry_enabled": True,
            "live_trading_enabled": False,
        })
        return item

    await asyncio.gather(*(inspect_technical(item) for item in shortlist))
    shortlist.sort(key=lambda item: (item.get("opportunity_score") is None, -(item.get("opportunity_score") or 0)))
    return {
        "exchange": "binance",
        "market_type": "usdt_m_perpetual",
        "quote_currency": "USDT",
        "short_selling_supported": True,
        "available_market_count": len(symbols),
        "observed_market_count": len(observed),
        "orderbook_candidate_count": len(candidates),
        "technical_analysis_count": len(shortlist),
        "buy_watch_count": sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_long"),
        "sell_watch_count": sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_short"),
        "request_error_count": errors,
        "results": shortlist,
        "paper_auto_entry_enabled": _paper_storage_is_durable(),
        "live_trading_enabled": False,
    }


@app.get("/scan/bybit/futures/opportunities")
async def scan_bybit_futures_opportunities(
    limit: int = Query(10, ge=5, le=20, description="تعداد قراردادهای دائمی USDT برتر"),
):
    """Scan public Bybit linear USDT perpetuals for confirmed BUY/SELL setups."""
    symbols = await asyncio.wait_for(get_bybit_futures_universe(limit=min(limit * 2, 40)), timeout=15.0)
    if not symbols:
        raise BybitMarketDataError("Bybit returned no eligible USDT linear perpetuals.")
    semaphore = asyncio.Semaphore(4)
    async def inspect_book(symbol: str):
        async with semaphore:
            book = await get_bybit_futures_orderbook(symbol)
        analysis = analyze_orderbook(book)
        if analysis.get("status") != "observed":
            return None
        analysis["contract_type"] = book.get("contract_type", "linear")
        analysis["contract_size"] = float(book.get("contract_size") or 1.0)
        analysis["estimated_total_cost_percent"] = round(
            float(analysis.get("spread_percent") or 0.0) + 0.10 + 0.10, 8
        )
        analysis["asset_class"] = (
            "gold_backed_token_perpetual" if symbol in ("XAUTUSDT", "PAXGUSDT")
            else "crypto_usdt_perpetual"
        )
        if symbol in ("XAUTUSDT", "PAXGUSDT"):
            analysis["instrument_note"] = "قرارداد آتی توکن با پشتوانه طلا؛ قیمت نقدی اونس XAU/USD نیست."
        analysis["short_selling_supported"] = True
        return analysis

    books = await asyncio.gather(*(inspect_book(symbol) for symbol in symbols), return_exceptions=True)
    observed = [item for item in books if isinstance(item, dict)]
    errors = sum(1 for item in books if isinstance(item, Exception))
    candidates = [item for item in observed if float(item.get("spread_percent") or 999) <= 0.50]
    candidates.sort(key=lambda item: (
        item.get("estimated_total_cost_percent", 999),
        -abs(float(item.get("notional_imbalance") or 0)),
    ))
    shortlist = candidates[:min(limit, 10)]

    async def inspect_technical(item: dict[str, Any]):
        symbol = str(item["symbol"])
        async with semaphore:
            histories = await asyncio.gather(
                get_bybit_futures_klines(symbol, "5m", 100),
                get_bybit_futures_klines(symbol, "15m", 100),
                return_exceptions=True,
            )
        now_ts = int(datetime.now(timezone.utc).timestamp())
        analyses = {}
        for label, history, interval in (("5m", histories[0], 300), ("15m", histories[1], 900)):
            if isinstance(history, Exception):
                analyses[label] = {"status": "unavailable", "message": str(history)[:160]}
                continue
            if len(history) < 55:
                analyses[label] = {"status": "insufficient_data", "candle_count": len(history)}
                continue
            close_time = int(history[-1]["time"]) + interval
            age = now_ts - close_time
            if age < 0 or age > (600 if interval == 300 else 900):
                analyses[label] = {"status": "unavailable", "data_quality_flags": ["stale_or_future_snapshot"]}
                continue
            analyses[label] = analyze_candles(
                history, expected_interval_seconds=interval, calculate_position_size=False
            )
            analyses[label]["latest_closed_candle_time"] = close_time
            analyses[label]["snapshot_age_seconds"] = age
        item["technical_analysis"] = analyses
        five, fifteen = analyses["5m"], analyses["15m"]
        aligned = (
            five.get("status") == "analyzed" and fifteen.get("status") == "analyzed"
            and abs(int(five.get("latest_closed_candle_time", 0)) - int(fifteen.get("latest_closed_candle_time", 0))) <= 900
        )
        pressure = item.get("orderbook_pressure")
        pressure_history = _record_orderbook_pressure(
            f"BYBIT_FUTURES:{symbol}", str(pressure or "balanced"), now_ts
        )
        persistent = (
            pressure == "buy_side" and pressure_history.get("persistent_buy_pressure")
        ) or (
            pressure == "sell_side" and pressure_history.get("persistent_sell_pressure")
        )
        item["pressure_persistence"] = pressure_history
        if aligned:
            score, classification, label, direction = score_directional_opportunity(
                five, fifteen, pressure, float(item.get("estimated_total_cost_percent") or 0.0), bool(persistent)
            )
        else:
            score, classification, label, direction = None, "technical_data_unavailable", "داده معتبر دو تایم‌فریم موجود نیست.", None
        item.update({
            "trade_direction": direction,
            "opportunity_score": score,
            "classification": classification,
            "classification_label": label,
            "trade_signal": direction if classification in ("multi_timeframe_watch_long", "multi_timeframe_watch_short") else None,
            "entry_price_reference": item.get("best_ask") if direction == "BUY" else item.get("best_bid"),
            "automatic_paper_entry_enabled": _paper_storage_is_durable(),
            "live_trading_enabled": False,
        })
        return item

    await asyncio.gather(*(inspect_technical(item) for item in shortlist))
    shortlist.sort(key=lambda item: (item.get("opportunity_score") is None, -(item.get("opportunity_score") or 0)))
    return {
        "exchange": "bybit",
        "market_type": "linear_usdt_perpetual",
        "quote_currency": "USDT",
        "short_selling_supported": True,
        "available_market_count": len(symbols),
        "market_symbols": symbols,
        "observed_market_count": len(observed),
        "orderbook_candidate_count": len(candidates),
        "technical_analysis_count": len(shortlist),
        "buy_watch_count": sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_long"),
        "sell_watch_count": sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_short"),
        "request_error_count": errors,
        "results": shortlist,
        "paper_auto_entry_enabled": _paper_storage_is_durable(),
        "live_trading_enabled": False,
    }


@app.get("/scan/kraken/futures/opportunities")
async def scan_kraken_futures_opportunities(
    limit: int = Query(10, ge=5, le=20, description="تعداد قراردادهای دائمی USD برتر"),
):
    """Scan public Kraken perpetual futures for symmetric BUY/SELL setups."""
    symbols = await asyncio.wait_for(get_kraken_futures_universe(limit=min(limit * 2, 30)), timeout=15.0)
    semaphore = asyncio.Semaphore(4)
    async def inspect_book(symbol: str):
        async with semaphore:
            book = await get_kraken_futures_orderbook(symbol)

            return None
        analysis["estimated_total_cost_percent"] = round(
            float(analysis.get("spread_percent") or 0.0) + 0.10 + 0.10, 8
        )
        analysis["asset_class"] = (
            "precious_metal_perpetual" if symbol in ("PF_XAUUSD", "PF_XAGUSD")
            else "energy_perpetual" if symbol in ("PF_WTIOILUSD", "PF_BRENTOILUSD", "PF_NATGASUSD")
            else "crypto_usd_perpetual"
        )
        if symbol == "PF_XAUUSD":
            analysis["instrument_note"] = "قرارداد دائمی مبتنی بر شاخص ۲۴/۷ طلا؛ قیمت اسپات نقدی XAU/USD نیست."
        elif symbol == "PF_XAGUSD":
            analysis["instrument_note"] = "قرارداد دائمی مبتنی بر شاخص ۲۴/۷ نقره؛ قیمت اسپات نقدی XAG/USD نیست."
        analysis["short_selling_supported"] = True
        return analysis

    books = await asyncio.gather(*(inspect_book(symbol) for symbol in symbols), return_exceptions=True)
    observed = [item for item in books if isinstance(item, dict)]
    errors = sum(1 for item in books if isinstance(item, Exception))
    spread_values = sorted(
        float(item["spread_percent"])
        for item in observed
        if item.get("spread_percent") is not None and float(item["spread_percent"]) >= 0
    )
    if spread_values:
        mid_index = len(spread_values) // 2
        median_spread = (
            spread_values[mid_index] if len(spread_values) % 2
            else (spread_values[mid_index - 1] + spread_values[mid_index]) / 2
        )
        spread_statistics = {
            "min_percent": round(spread_values[0], 6),
            "median_percent": round(median_spread, 6),
            "max_percent": round(spread_values[-1], 6),
            "within_0_5_percent": sum(value <= 0.5 for value in spread_values),
            "within_1_percent": sum(value <= 1.0 for value in spread_values),
            "within_1_5_percent": sum(value <= 1.5 for value in spread_values),
        }
    else:
        spread_statistics = {"available": False}
    logger.warning(
        "paper_kraken_spread_diagnostics markets=%s min=%s median=%s max=%s within_0_5=%s within_1=%s within_1_5=%s",
        len(spread_values),
        spread_statistics.get("min_percent"),
        spread_statistics.get("median_percent"),
        spread_statistics.get("max_percent"),
        spread_statistics.get("within_0_5_percent"),
        spread_statistics.get("within_1_percent"),
        spread_statistics.get("within_1_5_percent"),
    )
    candidates = [item for item in observed if float(item.get("spread_percent") or 999) <= 0.50]
    candidates.sort(key=lambda item: (
        item.get("estimated_total_cost_percent", 999),
        -abs(float(item.get("notional_imbalance") or 0)),
    ))
    shortlist = candidates[:min(limit, 10)]

    async def inspect_technical(item: dict[str, Any]):
        symbol = str(item["symbol"])
        async with semaphore:
            histories = await asyncio.gather(
                get_kraken_futures_candles(symbol, "5m", 100),
                get_kraken_futures_candles(symbol, "15m", 100),
                return_exceptions=True,
            )
        now_ts = int(datetime.now(timezone.utc).timestamp())
        analyses = {}
        for label, history, interval in (("5m", histories[0], 300), ("15m", histories[1], 900)):
            if isinstance(history, Exception):
                analyses[label] = {"status": "unavailable", "message": str(history)[:160]}
                continue
            if len(history) < 55:
                analyses[label] = {"status": "insufficient_data", "candle_count": len(history)}
                continue
            close_time = int(history[-1]["time"]) + interval
            age = now_ts - close_time
            if age < 0 or age > (600 if interval == 300 else 900):
                analyses[label] = {"status": "unavailable", "data_quality_flags": ["stale_or_future_snapshot"]}
                continue
            analyses[label] = analyze_candles(
                history, expected_interval_seconds=interval, calculate_position_size=False
            )
            analyses[label]["latest_closed_candle_time"] = close_time
            analyses[label]["snapshot_age_seconds"] = age
        item["technical_analysis"] = analyses
        five, fifteen = analyses["5m"], analyses["15m"]
        aligned = (
            five.get("status") == "analyzed" and fifteen.get("status") == "analyzed"
            and abs(int(five.get("latest_closed_candle_time", 0)) - int(fifteen.get("latest_closed_candle_time", 0))) <= 900
        )
        pressure = item.get("orderbook_pressure")
        pressure_history = _record_orderbook_pressure(
            f"KRAKEN_FUTURES:{symbol}", str(pressure or "balanced"), now_ts
        )
        persistent = (
            pressure == "buy_side" and pressure_history.get("persistent_buy_pressure")
        ) or (
            pressure == "sell_side" and pressure_history.get("persistent_sell_pressure")
        )
        item["pressure_persistence"] = pressure_history
        if aligned:
            score, classification, label, direction = score_directional_opportunity(
                five, fifteen, pressure, float(item.get("estimated_total_cost_percent") or 0.0), bool(persistent)
            )
        else:
            score, classification, label, direction = None, "technical_data_unavailable", "داده معتبر دو تایم‌فریم موجود نیست.", None
        item.update({
            "trade_direction": direction,
            "opportunity_score": score,
            "classification": classification,
            "classification_label": label,
            "trade_signal": direction if classification in ("multi_timeframe_watch_long", "multi_timeframe_watch_short") else None,
            "entry_price_reference": item.get("best_ask") if direction == "BUY" else item.get("best_bid"),
            "automatic_paper_entry_enabled": _paper_storage_is_durable(),
            "live_trading_enabled": False,
        })
        return item

    await asyncio.gather(*(inspect_technical(item) for item in shortlist))
    shortlist.sort(key=lambda item: (item.get("opportunity_score") is None, -(item.get("opportunity_score") or 0)))
    return {
        "exchange": "kraken",
        "market_type": "derivatives_perpetual",
        "quote_currency": "USD",
        "short_selling_supported": True,
        "available_market_count": len(symbols),
        "market_symbols": symbols,
        "observed_market_count": len(observed),
        "spread_statistics": spread_statistics,
        "orderbook_candidate_count": len(candidates),
        "technical_analysis_count": len(shortlist),
        "buy_watch_count": sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_long"),
        "sell_watch_count": sum(1 for item in shortlist if item.get("classification") == "multi_timeframe_watch_short"),
        "request_error_count": errors,
        "results": shortlist,
        "paper_auto_entry_enabled": _paper_storage_is_durable(),
        "live_trading_enabled": False,
    }


@app.get("/scan/forex/opportunities")
async def scan_forex_opportunities():
    """Read-only major FX scan; no invented volume and no automatic entries."""
    if not twelvedata_is_configured():
        return {
            "provider": "twelve_data",
            "enabled": False,
            "reason": "api_key_required",
            "required_environment_variable": "TWELVEDATA_API_KEY",
            "symbols": list(DEFAULT_FX_SYMBOLS),
            "results": [],
            "paper_auto_entry_enabled": False,
            "live_trading_enabled": False,
            "message": "برای دریافت داده زنده فارکس، کلید API باید فقط در متغیرهای خصوصی Render تنظیم شود.",
        }

    semaphore = asyncio.Semaphore(3)
    async def inspect_fx(symbol: str):
        async with semaphore:
            results = await asyncio.gather(
                get_fx_candles(symbol, "5min", 100),
                get_fx_candles(symbol, "15min", 100),
                get_fx_quote(symbol),
                return_exceptions=True,
            )
        labels = ("5m", "15m", "quote")
        failures = {labels[index]: str(value)[:180] for index, value in enumerate(results) if isinstance(value, Exception)}
        if failures:
            return {
                "symbol": symbol,
                "status": "data_unavailable",
                "errors": failures,
                "trade_signal": None,
                "paper_auto_entry_enabled": False,
            }
        five_raw, fifteen_raw, quote = results
        now_ts = int(datetime.now(timezone.utc).timestamp())
        five_close_time = int(five_raw[-1]["time"]) + 300
        fifteen_close_time = int(fifteen_raw[-1]["time"]) + 900
        five_age = now_ts - five_close_time
        fifteen_age = now_ts - fifteen_close_time
        quote_age = now_ts - int(quote.get("quote_timestamp_unix") or 0)
        if not (0 <= five_age <= 600 and 0 <= fifteen_age <= 900 and abs(five_close_time - fifteen_close_time) <= 900 and 0 <= quote_age <= 180):
            return {
                "symbol": symbol,
                "status": "stale_or_misaligned_data",
                "latest_5m_close_time": five_close_time,
                "latest_15m_close_time": fifteen_close_time,
                "quote_age_seconds": quote_age,
                "trade_signal": None,
                "paper_auto_entry_enabled": False,
            }
        five = analyze_price_action_candles(five_raw, 300)
        fifteen = analyze_price_action_candles(fifteen_raw, 900)
        score, classification, label, direction = score_price_action_opportunity(
            five, fifteen, quote.get("spread_percent")
        )
        return {
            "symbol": symbol,
            "asset_class": "precious_metal_spot" if symbol.startswith(("XAU/", "XAG/")) else "forex",
            "status": "analyzed" if five.get("status") == "analyzed" and fifteen.get("status") == "analyzed" else "data_unavailable",
            "quote": quote,
            "technical_analysis": {"5m": five, "15m": fifteen},
            "opportunity_score": score,
            "classification": classification,
            "classification_label": label,
            "trade_direction": direction,
            "trade_signal": direction if classification in ("multi_timeframe_watch_long", "multi_timeframe_watch_short") else None,
            "paper_auto_entry_enabled": False,
            "live_trading_enabled": False,
        }

    results = await asyncio.gather(*(inspect_fx(symbol) for symbol in DEFAULT_FX_SYMBOLS), return_exceptions=True)
    normalized = [
        ({"status": "request_failed", "error": str(item)[:180], "trade_signal": None}
         if isinstance(item, Exception) else item)
        for item in results
    ]
    return {
        "provider": "twelve_data",
        "market_type": "forex_and_precious_metals",
        "symbols_scanned": len(DEFAULT_FX_SYMBOLS),
        "buy_watch_count": sum(1 for item in normalized if item.get("classification") == "multi_timeframe_watch_long"),
        "sell_watch_count": sum(1 for item in normalized if item.get("classification") == "multi_timeframe_watch_short"),
        "results": normalized,
        "paper_auto_entry_enabled": False,
        "live_trading_enabled": False,
        "message": "داده فارکس بدون حجم ساختگی تحلیل می‌شود؛ نتیجه فعلاً فقط سیگنال پایش است.",
    }


@app.get("/analysis/nobitex/{symbol}")
async def analyze_nobitex_symbol(
    symbol: str,
    resolution: str = Query("60", description="بازه کندل: 1، 5، 15، 30، 60 یا D"),
    countback: int = Query(120, ge=55, le=500, description="تعداد کندل‌های تاریخچه"),
    risk_budget_toman: float = Query(200000, gt=0, le=200000, description="بودجه ریسک نظری هر معامله به تومان"),
):
    try:
        candles = await get_nobitex_ohlc_history(symbol, resolution, countback)
        result = analyze_candles(candles, risk_budget_toman)
        return {
            "exchange": "nobitex",
            "symbol": symbol.upper(),
            "resolution": resolution,
            "currency_note": "قیمت بازارهای IRT به تومان تبدیل شده است.",
            "analysis": result,
            "trading_mode": "paper",
            "live_trading_enabled": False,
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except NobitexDataError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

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

# Paper account: PostgreSQL persistence when DATABASE_URL is configured.
# In-memory fallback remains available during initial setup, but it is not durable.
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
PAPER_STARTING_CAPITAL_TOMAN = 50_000_000.0
# New paper accounts start clean; historical demo P&L must never be counted as strategy performance.
PAPER_ACCOUNT = {
    "starting_capital_toman": PAPER_STARTING_CAPITAL_TOMAN,
    "cash_toman": PAPER_STARTING_CAPITAL_TOMAN,
    "positions": {},
    "journal": [],
    "next_trade_id": 1,
}
PAPER_STORAGE_MODE = "memory_fallback"

# Independent USD-denominated paper ledger for global markets; starts with virtual capital only.
GLOBAL_PAPER_ACCOUNT = new_global_paper_account(10_000.0)
GLOBAL_PAPER_ACCOUNT_LOCK = threading.RLock()
GLOBAL_PAPER_FEE_RATE = 0.0005
GLOBAL_PAPER_EXIT_SLIPPAGE_RATE = 0.0005
GLOBAL_PAPER_MIN_SCORE = 80.0
GLOBAL_PAPER_MAX_COST_PERCENT = 0.75


def _paper_daily_realized_loss_toman(now: datetime | None = None) -> float:
    """Conservative sum of realized losses closed on the current UTC date."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current_date = current.astimezone(timezone.utc).date()
    loss = 0.0
    for trade in PAPER_ACCOUNT["journal"]:
        closed_at = trade.get("closed_at")
        if not closed_at:
            continue
        try:
            closed = datetime.fromisoformat(str(closed_at).replace("Z", "+00:00"))
            if closed.tzinfo is None:
                closed = closed.replace(tzinfo=timezone.utc)
            if closed.astimezone(timezone.utc).date() == current_date:
                loss += max(0.0, -float(trade.get("realized_pnl_toman", 0.0)))
        except (TypeError, ValueError):
            continue
    return round(loss, 2)


def _paper_open_risk_toman() -> float:
    return sum(float(p.get("planned_loss_toman", 0.0)) for p in PAPER_ACCOUNT["positions"].values())


def _paper_ledger_reconciliation() -> dict[str, Any]:
    """Reconcile the cash ledger against realized P&L and entry fees on open positions."""
    invested = sum(float(p.get("position_value_toman", 0.0)) for p in PAPER_ACCOUNT["positions"].values())
    realized_pnl = sum(float(t.get("realized_pnl_toman", 0.0)) for t in PAPER_ACCOUNT["journal"])
    open_entry_fees = sum(float(p.get("entry_fee_toman", 0.0)) for p in PAPER_ACCOUNT["positions"].values())
    actual_equity = float(PAPER_ACCOUNT["cash_toman"]) + invested
    expected_equity = (
        float(PAPER_ACCOUNT["starting_capital_toman"])
        + realized_pnl
        - open_entry_fees
    )
    difference = actual_equity - expected_equity
    return {
        "is_consistent": math.isfinite(difference) and abs(difference) <= 0.02,
        "actual_equity_toman": round(actual_equity, 2),
        "expected_equity_toman": round(expected_equity, 2),
        "difference_toman": round(difference, 2),
        "realized_pnl_toman": round(realized_pnl, 2),
        "open_entry_fees_toman": round(open_entry_fees, 2),
        "tolerance_toman": 0.02,
    }


def _db_connect():
    if not DATABASE_URL:
        return None
    # Neon commonly provides postgres://; psycopg accepts postgresql://.
    dsn = DATABASE_URL.replace("postgres://", "postgresql://", 1)
    return psycopg.connect(dsn, connect_timeout=10)


def _persist_paper_account():
    if not DATABASE_URL:
        return
    with _db_connect() as conn:
        conn.execute(
            """
            INSERT INTO paper_account (id, starting_capital_toman, cash_toman, next_trade_id)
            VALUES (1, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                starting_capital_toman = EXCLUDED.starting_capital_toman,
                cash_toman = EXCLUDED.cash_toman,
                next_trade_id = EXCLUDED.next_trade_id
            """,
            (
                PAPER_ACCOUNT["starting_capital_toman"],
                PAPER_ACCOUNT["cash_toman"],
                PAPER_ACCOUNT["next_trade_id"],
            ),
        )
        conn.execute("DELETE FROM paper_trades")
        all_trades = list(PAPER_ACCOUNT["positions"].values()) + PAPER_ACCOUNT["journal"]
        for trade in all_trades:
            conn.execute(
                "INSERT INTO paper_trades (trade_id, status, trade_data) VALUES (%s, %s, %s)",
                (trade["trade_id"], trade["status"], Jsonb(trade)),
            )


def _initialize_paper_storage():
    global PAPER_STORAGE_MODE
    if not DATABASE_URL:
        return
    with _db_connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_account (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                starting_capital_toman DOUBLE PRECISION NOT NULL,
                cash_toman DOUBLE PRECISION NOT NULL,
                next_trade_id INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_trades (
                trade_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                trade_data JSONB NOT NULL
            )
            """
        )
        account = conn.execute(
            "SELECT starting_capital_toman, cash_toman, next_trade_id FROM paper_account WHERE id = 1"
        ).fetchone()
        if account is None:
            # Start with a clean paper ledger; never import synthetic legacy P&L.
            conn.execute(
                """
                INSERT INTO paper_account (id, starting_capital_toman, cash_toman, next_trade_id)
                VALUES (1, %s, %s, 1)
                """,
                (PAPER_STARTING_CAPITAL_TOMAN, PAPER_STARTING_CAPITAL_TOMAN),
            )
        else:
            PAPER_ACCOUNT["starting_capital_toman"] = float(account[0])
            PAPER_ACCOUNT["cash_toman"] = float(account[1])
            PAPER_ACCOUNT["next_trade_id"] = int(account[2])
            PAPER_ACCOUNT["positions"] = {}
            PAPER_ACCOUNT["journal"] = []
            rows = conn.execute(
                "SELECT trade_data FROM paper_trades ORDER BY trade_id"
            ).fetchall()
            for (trade,) in rows:
                if trade.get("status") == "open":
                    PAPER_ACCOUNT["positions"][str(trade["trade_id"])] = trade
                else:
                    PAPER_ACCOUNT["journal"].append(trade)
    PAPER_STORAGE_MODE = "postgresql"


def _initialize_global_paper_storage():
    """Create/restore an isolated USD paper ledger in the existing durable PostgreSQL database."""
    if not DATABASE_URL:
        return
    with _db_connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS global_paper_account (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                starting_capital_usd DOUBLE PRECISION NOT NULL,
                cash_usd DOUBLE PRECISION NOT NULL,
                next_trade_id INTEGER NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS global_paper_trades (
                trade_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                trade_data JSONB NOT NULL
            )
        """)
        account = conn.execute(
            "SELECT starting_capital_usd, cash_usd, next_trade_id FROM global_paper_account WHERE id = 1"
        ).fetchone()
        if account is None:
            conn.execute(
                "INSERT INTO global_paper_account (id, starting_capital_usd, cash_usd, next_trade_id) VALUES (1, %s, %s, 1)",
                (GLOBAL_PAPER_ACCOUNT["starting_capital_usd"], GLOBAL_PAPER_ACCOUNT["cash_usd"]),
            )
        else:
            GLOBAL_PAPER_ACCOUNT["starting_capital_usd"] = float(account[0])
            GLOBAL_PAPER_ACCOUNT["cash_usd"] = float(account[1])
            GLOBAL_PAPER_ACCOUNT["next_trade_id"] = int(account[2])
            GLOBAL_PAPER_ACCOUNT["positions"] = {}
            GLOBAL_PAPER_ACCOUNT["journal"] = []
            for (trade,) in conn.execute("SELECT trade_data FROM global_paper_trades ORDER BY trade_id").fetchall():
                if trade.get("status") == "open":
                    GLOBAL_PAPER_ACCOUNT["positions"][str(trade["trade_id"])] = trade
                else:
                    GLOBAL_PAPER_ACCOUNT["journal"].append(trade)


def _persist_global_paper_account():
    if not DATABASE_URL:
        return
    with _db_connect() as conn:
        conn.execute(
            """
            INSERT INTO global_paper_account (id, starting_capital_usd, cash_usd, next_trade_id)
            VALUES (1, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                starting_capital_usd = EXCLUDED.starting_capital_usd,
                cash_usd = EXCLUDED.cash_usd,
                next_trade_id = EXCLUDED.next_trade_id
            """,
            (
                GLOBAL_PAPER_ACCOUNT["starting_capital_usd"],
                GLOBAL_PAPER_ACCOUNT["cash_usd"],
                GLOBAL_PAPER_ACCOUNT["next_trade_id"],
            ),
        )
        conn.execute("DELETE FROM global_paper_trades")
        for trade in list(GLOBAL_PAPER_ACCOUNT["positions"].values()) + GLOBAL_PAPER_ACCOUNT["journal"]:
            conn.execute(
                "INSERT INTO global_paper_trades (trade_id, status, trade_data) VALUES (%s, %s, %s)",
                (trade["trade_id"], trade["status"], Jsonb(trade)),
            )


def _open_global_paper_trade(
    *, symbol: str, market: str, side: str, entry: float, stop: float,
    target: float, score: float, quote_currency: str,
    contract_type: str = "linear", contract_size: float = 1.0
) -> dict[str, Any]:
    if not _paper_storage_is_durable():
        return {"rejected_reason": "durable_postgresql_storage_unavailable"}
    with GLOBAL_PAPER_ACCOUNT_LOCK:
        result = open_global_position(
            GLOBAL_PAPER_ACCOUNT,
            symbol=symbol,
            market=market,
            side=side,
            entry_price=entry,
            stop_price=stop,
            target_price=target,
            score=score,
            fee_rate=GLOBAL_PAPER_FEE_RATE,
            risk_fraction=0.005,
            max_open_risk_fraction=0.02,
            max_exposure_fraction=0.20,
            max_positions=5,
            contract_type=contract_type,
            contract_size=contract_size,
            quote_currency=quote_currency,
        )
        if result.get("trade"):
            result["trade"]["quote_currency"] = quote_currency
            _persist_global_paper_account()
        return result


def _close_global_paper_trade(trade_id: str, price: float, reason: str) -> dict[str, Any] | None:
    with GLOBAL_PAPER_ACCOUNT_LOCK:
        closed = close_global_position(
            GLOBAL_PAPER_ACCOUNT, trade_id, price, reason,
            fee_rate=GLOBAL_PAPER_FEE_RATE,
            slippage_rate=GLOBAL_PAPER_EXIT_SLIPPAGE_RATE,
        )
        if closed:
            _persist_global_paper_account()
        return closed


def _paper_storage_is_durable() -> bool:
    """Only PostgreSQL-backed paper ledgers are safe for automatic entries."""
    return bool(DATABASE_URL) and PAPER_STORAGE_MODE == "postgresql"


def _storage_description():
    return "postgresql_persistent" if _paper_storage_is_durable() else "in_memory_fallback_database_not_configured"

# Background paper monitor: checks public Nobitex best-bid prices while the service is running.
PAPER_MONITOR_INTERVAL_SECONDS = 10
PAPER_MONITOR_STATE = {
    "enabled": True,
    "interval_seconds": PAPER_MONITOR_INTERVAL_SECONDS,
    "last_check_at": None,
    "last_error": None,
    "last_closed_trades": [],
}
PAPER_MONITOR_TASK = None

# Autonomous market scanning and paper execution. This never places exchange orders.
PAPER_AUTO_SCAN_INTERVAL_SECONDS = max(30, int(os.getenv("PAPER_AUTO_SCAN_INTERVAL_SECONDS", "60")))
PAPER_AUTO_SCAN_STATE = {
    "enabled": True,
    "interval_seconds": PAPER_AUTO_SCAN_INTERVAL_SECONDS,
    "last_started_at": None,
    "last_completed_at": None,
    "last_error": None,
    "scan_count": 0,
    "last_scan_summary": None,
    "last_entry_diagnostics": None,
    "last_top_candidates": [],
    "last_auto_opened_trades": [],
    "last_usd_market_context": None,
    "last_usdt_market_context": None,
    "last_forex_scan_at": None,
    "last_forex_scan_summary": None,
    "last_futures_scan_at": None,
    "last_futures_scan_summary": None,
    "last_global_paper_entries": [],
    "last_global_paper_entry_diagnostics": None,
}
PAPER_AUTO_SCAN_TASK = None
PAPER_AUTO_SCAN_LOCK = asyncio.Lock()

# Operational health checks and one daily Telegram summary (when configured).
PAPER_HEALTH_CHECK_INTERVAL_SECONDS = 300
PAPER_HEALTH_DAILY_REPORT_INTERVAL_SECONDS = 86400
PAPER_HEALTH_TASK = None
PAPER_HEALTH_STATE = {
    "last_check_at": None,
    "last_status": "unknown",
    "checks_count": 0,
    "last_alert_at": None,
    "last_daily_report_at": None,
    "daily_report_delivery": "awaiting_telegram_configuration",
}
PAPER_AUTO_ENTRY_MIN_SCORE = 80.0
PAPER_AUTO_MAX_ENTRY_DRIFT_PERCENT = 0.30
PAPER_AUTO_MAX_ESTIMATED_COST_PERCENT = 1.0
PAPER_AUTO_MIN_SIDE_DEPTH_TOMAN = 20_000_000.0
PAPER_AUTO_STOP_LOSS_COOLDOWN_SECONDS = 1800


def _paper_symbol_cooldown_remaining_seconds(symbol: str, now: datetime | None = None) -> int:
    """Prevent a stopped-out symbol from being re-entered immediately; journal survives restarts."""
    normalized = str(symbol or "").strip().upper()
    if not normalized:
        return 0
    latest_trade = None
    latest_closed_at = None
    for trade in PAPER_ACCOUNT.get("journal", []):
        if str(trade.get("symbol", "")).strip().upper() != normalized:
            continue
        raw_closed_at = trade.get("closed_at")
        if not raw_closed_at:
            continue
        try:
            closed_at = datetime.fromisoformat(str(raw_closed_at).replace("Z", "+00:00"))
            if closed_at.tzinfo is None:
                closed_at = closed_at.replace(tzinfo=timezone.utc)
            closed_at = closed_at.astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError):
            continue
        if latest_closed_at is None or closed_at > latest_closed_at:
            latest_trade = trade
            latest_closed_at = closed_at
    if latest_trade is None or latest_trade.get("exit_reason") != "stop_loss":
        return 0
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    elapsed = max(0.0, (current.astimezone(timezone.utc) - latest_closed_at).total_seconds())
    return max(0, int(math.ceil(PAPER_AUTO_STOP_LOSS_COOLDOWN_SECONDS - elapsed)))


def _close_paper_position(trade_id: str, exit_price: float, exit_reason: str):
    with PAPER_ACCOUNT_LOCK:
        return _close_paper_position_locked(trade_id, exit_price, exit_reason)


def _close_paper_position_locked(trade_id: str, exit_price: float, exit_reason: str):
    trade = PAPER_ACCOUNT["positions"].get(trade_id)
    if trade is None:
        return None
    proceeds = trade["quantity"] * exit_price
    pnl = proceeds - trade["position_value_toman"]
    fee_rate = float(trade.get("fee_percent_per_side", PAPER_FEE_PERCENT_PER_SIDE)) / 100.0
    slippage_rate = float(trade.get(
        "slippage_buffer_percent_round_trip",
        PAPER_SLIPPAGE_BUFFER_PERCENT_ROUND_TRIP,
    )) / 100.0
    entry_fee = float(trade.get("entry_fee_toman", 0.0))
    exit_fee = proceeds * fee_rate
    slippage_cost = trade["quantity"] * (float(trade["entry"]) + exit_price) * slippage_rate / 2.0
    pnl = proceeds - trade["position_value_toman"] - entry_fee - exit_fee - slippage_cost
    closed = {
        **trade,
        "exit_price": exit_price,
        "proceeds_toman": round(proceeds, 2),
        "entry_fee_toman": round(entry_fee, 2),
        "exit_fee_toman": round(exit_fee, 2),
        "estimated_slippage_cost_toman": round(slippage_cost, 2),
        "realized_pnl_toman": round(pnl, 2),
        "closed_at": datetime.now(timezone.utc).isoformat(),
        "exit_reason": exit_reason,
        "status": "closed",
    }
    previous_cash = PAPER_ACCOUNT["cash_toman"]
    PAPER_ACCOUNT["cash_toman"] += proceeds - exit_fee - slippage_cost
    del PAPER_ACCOUNT["positions"][trade_id]
    PAPER_ACCOUNT["journal"].append(closed)
    try:
        _persist_paper_account()
    except Exception as exc:
        # Restore the exact pre-close state if the durable write fails.
        PAPER_ACCOUNT["cash_toman"] = previous_cash
        PAPER_ACCOUNT["positions"][trade_id] = trade
        PAPER_ACCOUNT["journal"].remove(closed)
        raise HTTPException(
            status_code=503,
            detail="ذخیره بستن معامله در PostgreSQL ناموفق بود؛ معامله در حساب آزمایشی باز باقی ماند.",
        ) from exc
    return closed


async def _paper_monitor_loop():
    while True:
        closed_this_cycle = []
        try:
            # Snapshot IDs; re-check each position after the network request.
            for trade_id, snapshot in list(PAPER_ACCOUNT["positions"].items()):
                try:
                    book = await get_nobitex_orderbook(snapshot["symbol"])
                except (NobitexDataError, ValueError):
                    continue
                bids = book.get("bids") or []
                if not bids:
                    continue
                # A long position exits by selling, so use best bid (not last or mid).
                executable_bid = float(bids[0]["price"])
                reason = None
                if executable_bid <= float(snapshot["stop"]):
                    reason = "stop_loss"
                elif executable_bid >= float(snapshot["target"]):
                    reason = "take_profit"
                if reason and trade_id in PAPER_ACCOUNT["positions"]:
                    closed = _close_paper_position(trade_id, executable_bid, reason)
                    if closed:
                        closed_this_cycle.append({
                            "trade_id": trade_id,
                            "symbol": snapshot["symbol"],
                            "exit_price": executable_bid,
                            "exit_reason": reason,
                            "realized_pnl_toman": closed["realized_pnl_toman"],
                        })
                        await _send_telegram_alert(
                            f"🔔 معامله آزمایشی بسته شد: {snapshot['symbol']}\n"
                            f"علت: {'حد سود' if reason == 'take_profit' else 'حد ضرر'}\n"
                            f"قیمت خروج: {executable_bid:,.8g}\n"
                            f"سود/زیان خالص تخمینی: {closed['realized_pnl_toman']:,.0f} تومان\n"
                            f"شناسه معامله: {trade_id}"
                        )
            # Global positions are marked independently from the IRT/Nobitex ledger.
            for trade_id, snapshot in list(GLOBAL_PAPER_ACCOUNT["positions"].items()):
                try:
                    if snapshot.get("market") == "bybit_linear":
                        mark = await get_bybit_futures_mark_price(snapshot["symbol"])
                        exit_quote = mark
                    elif snapshot.get("market") == "kraken_futures":
                        mark = await get_kraken_futures_mark_price(snapshot["symbol"])
                        exit_quote = mark
                    elif snapshot.get("market") == "binance_usdm":
                        mark = await get_binance_futures_mark_price(snapshot["symbol"])
                        exit_quote = mark
                    elif snapshot.get("market") == "twelve_data_fx":
                        fx_quote = await get_fx_quote(snapshot["symbol"])
                        exit_quote = float(fx_quote.get("bid") if snapshot["side"] == "LONG" else fx_quote.get("ask") or 0)
                        if exit_quote <= 0:
                            continue
                    else:
                        continue
                except Exception:
                    continue
                with GLOBAL_PAPER_ACCOUNT_LOCK:
                    reason = mark_global_position(GLOBAL_PAPER_ACCOUNT, trade_id, exit_quote)
                if reason:
                    closed = _close_global_paper_trade(trade_id, exit_quote, reason)
                    if closed:
                        closed_this_cycle.append({
                            "trade_id": trade_id,
                            "symbol": snapshot["symbol"],
                            "market": snapshot.get("market"),
                            "side": snapshot.get("side"),
                            "exit_reason": reason,
                            "realized_pnl_usd": closed["realized_pnl_usd"],
                        })
                        await _send_telegram_alert(
                            f"🔔 معامله جهانی آزمایشی بسته شد: {snapshot['symbol']} {snapshot['side']}\n"
                            f"علت: {'حد سود' if reason == 'take_profit' else 'حد ضرر'}\n"
                            f"سود/زیان خالص: {closed['realized_pnl_usd']:.2f} USD\n"
                            f"شناسه: {trade_id}"
                        )
            PAPER_MONITOR_STATE["last_check_at"] = datetime.now(timezone.utc).isoformat()
            PAPER_MONITOR_STATE["last_error"] = None
            PAPER_MONITOR_STATE["last_closed_trades"] = closed_this_cycle
        except Exception as exc:
            # Keep the background task alive; alert only when the error changes.
            error_text = str(exc)[:300]
            if error_text != PAPER_MONITOR_STATE.get("last_error"):
                await _send_telegram_alert(f"⚠️ خطا در پایش معاملات آزمایشی همراه‌تریدر:\n{error_text}")
            PAPER_MONITOR_STATE["last_error"] = error_text
        await asyncio.sleep(PAPER_MONITOR_INTERVAL_SECONDS)


@app.on_event("startup")
async def start_paper_monitor():
    global PAPER_MONITOR_TASK, PAPER_AUTO_SCAN_TASK
    logger.warning("paper_background_startup_begin")
    _initialize_paper_storage()
    _initialize_global_paper_storage()
    if PAPER_MONITOR_TASK is None or PAPER_MONITOR_TASK.done():
        PAPER_MONITOR_TASK = asyncio.create_task(_paper_monitor_loop())
    if PAPER_AUTO_SCAN_TASK is None or PAPER_AUTO_SCAN_TASK.done():
        PAPER_AUTO_SCAN_TASK = asyncio.create_task(_paper_auto_scan_loop())
    logger.warning(
        "paper_background_tasks_created scan_task_present=%s scan_task_done=%s monitor_task_present=%s",
        PAPER_AUTO_SCAN_TASK is not None,
        PAPER_AUTO_SCAN_TASK.done() if PAPER_AUTO_SCAN_TASK is not None else True,
        PAPER_MONITOR_TASK is not None,
    )
    global PAPER_HEALTH_TASK
    if PAPER_HEALTH_TASK is None or PAPER_HEALTH_TASK.done():
        PAPER_HEALTH_TASK = asyncio.create_task(_paper_health_report_loop())


@app.on_event("shutdown")
async def stop_paper_monitor():
    global PAPER_MONITOR_TASK, PAPER_AUTO_SCAN_TASK
    for task_name in ("PAPER_MONITOR_TASK", "PAPER_AUTO_SCAN_TASK", "PAPER_HEALTH_TASK"):
        task = globals().get(task_name)
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            globals()[task_name] = None


@app.get("/paper/security/status")
def paper_security_status():
    return {
        "paper_mutations_enabled": bool(PAPER_API_TOKEN),
        "authentication": "bearer_token_required",
        "live_trading_enabled": False,
        "message": "اگر PAPER_API_TOKEN تنظیم نشده باشد، باز و بسته کردن معامله آزمایشی مسدود است.",
    }


@app.get("/paper/monitor/status")
def paper_monitor_status():
    return {
        **PAPER_MONITOR_STATE,
        "open_position_count": len(PAPER_ACCOUNT["positions"]),
        "live_trading_enabled": False,
        "note": "پایش فقط هنگام فعال بودن سرویس انجام می‌شود؛ قیمت خروج موقعیت خرید بر اساس بهترین سفارش خرید عمومی نوبیتکس است.",
    }


class PaperOpenRequest(BaseModel):
    symbol: str = Field(min_length=2, max_length=24)
    entry: float = Field(gt=0, allow_inf_nan=False)
    stop: float = Field(gt=0, allow_inf_nan=False)
    target: float = Field(gt=0, allow_inf_nan=False)

class PaperCloseRequest(BaseModel):
    exit_price: float = Field(gt=0, allow_inf_nan=False)

@app.get("/paper/global/account")
def global_paper_account():
    return {
        **global_account_snapshot(GLOBAL_PAPER_ACCOUNT),
        "persistence": _storage_description(),
        "durable_storage_ready": _paper_storage_is_durable(),
        "automatic_global_paper_entries": _paper_storage_is_durable(),
        "risk_policy": {
            "risk_per_trade_percent": 0.5,
            "max_total_open_risk_percent": 2.0,
            "max_position_exposure_percent": 20.0,
            "maximum_open_positions": 5,
            "fee_percent_per_side": GLOBAL_PAPER_FEE_RATE * 100,
            "exit_slippage_percent": GLOBAL_PAPER_EXIT_SLIPPAGE_RATE * 100,
        },
        "live_trading_enabled": False,
    }


@app.get("/paper/global/journal")
def global_paper_journal():
    return {
        "mode": "paper",
        "currency": "USD",
        "trades": GLOBAL_PAPER_ACCOUNT["journal"],
        "count": len(GLOBAL_PAPER_ACCOUNT["journal"]),
        "live_trading_enabled": False,
    }


@app.get("/paper/account")
def paper_account():
    positions = list(PAPER_ACCOUNT["positions"].values())
    invested = sum(p["position_value_toman"] for p in positions)
    open_risk = sum(p["planned_loss_toman"] for p in positions)
    daily_loss = _paper_daily_realized_loss_toman()
    remaining_daily_risk = max(0.0, float(settings.max_daily_loss_toman) - daily_loss - open_risk)
    return {
        "mode": "paper",
        "starting_capital_toman": PAPER_ACCOUNT["starting_capital_toman"],
        "cash_toman": round(PAPER_ACCOUNT["cash_toman"], 2),
        "invested_toman": round(invested, 2),
        "equity_toman": round(PAPER_ACCOUNT["cash_toman"] + invested, 2),
        "open_position_count": len(positions),
        "open_risk_toman": round(open_risk, 2),
        "daily_realized_loss_toman": round(daily_loss, 2),
        "remaining_daily_risk_budget_toman": round(remaining_daily_risk, 2),
        "risk_safety_factor": PAPER_RISK_SAFETY_FACTOR,
        "max_position_exposure_percent": PAPER_MAX_POSITION_EXPOSURE_PERCENT,
        "positions": positions,
        "live_trading_enabled": False,
        "persistence": _storage_description(),
        "durable_storage_ready": _paper_storage_is_durable(),
        "ledger_reconciliation": _paper_ledger_reconciliation(),
    }

@app.get("/paper/journal")
def paper_journal():
    return {
        "mode": "paper",
        "trades": PAPER_ACCOUNT["journal"],
        "count": len(PAPER_ACCOUNT["journal"]),
        "live_trading_enabled": False,
    }

@app.get("/paper/notifications/status")
def paper_notifications_status():
    return {
        **_telegram_notification_status(),
        "live_trading_enabled": False,
    }


@app.post("/paper/notifications/test", dependencies=[Depends(require_paper_api_token)])
async def paper_notifications_test():
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise HTTPException(
            status_code=503,
            detail="برای تست اعلان، TELEGRAM_BOT_TOKEN و TELEGRAM_CHAT_ID را در Environment سرویس Render تنظیم کنید.",
        )
    sent = await _send_telegram_alert("✅ اتصال اعلان‌های همراه‌تریدر برقرار است. این یک پیام آزمایشی Paper Trading است.")
    if not sent:
        raise HTTPException(status_code=502, detail="ارسال پیام تلگرام ناموفق بود؛ تنظیمات ربات و دسترسی شبکه را بررسی کنید.")
    return {"sent": True, "provider": "telegram", "live_trading_enabled": False}


@app.get("/paper/dashboard")
async def paper_dashboard():
    """Single read-only endpoint for the complete current paper-trading situation."""
    usd_context = await get_usd_market_context()
    account = paper_account()
    journal = paper_journal()
    closed_trades = journal.get("trades", [])
    realized_pnl = sum(float(item.get("realized_pnl_toman", 0.0)) for item in closed_trades)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "paper",
        "automation": paper_automation_status(),
        "usd_market_context": usd_context,
        "monitor": paper_monitor_status(),
        "account": account,
        "global_paper_account": global_account_snapshot(GLOBAL_PAPER_ACCOUNT),
        "global_paper_recent_trades": GLOBAL_PAPER_ACCOUNT["journal"][-10:],
        "closed_trade_count": len(closed_trades),
        "realized_pnl_toman": round(realized_pnl, 2),
        "recent_closed_trades": closed_trades[-10:],
        "live_trading_enabled": False,
        "notification_delivery": _telegram_notification_status(),
        "health": _paper_health_snapshot(),
        "health_monitor": PAPER_HEALTH_STATE,
    }


@app.post("/paper/open", dependencies=[Depends(require_paper_api_token)])
def paper_open(request: PaperOpenRequest):
    with PAPER_ACCOUNT_LOCK:
        return _paper_open_locked(request)


def _paper_open_locked(request: PaperOpenRequest):
    if not _paper_storage_is_durable():
        raise HTTPException(
            status_code=503,
            detail="ورود آزمایشی تا زمان اتصال و تأیید PostgreSQL پایدار مسدود است؛ داده حافظه موقت پس از راه‌اندازی مجدد از بین می‌رود.",
        )
    symbol = request.symbol.strip().upper()
    if not all(ch.isalnum() or ch == '_' for ch in symbol) or len(symbol) > 24:
        raise HTTPException(status_code=400, detail="نماد نامعتبر است.")
    if request.stop >= request.entry:
        raise HTTPException(status_code=400, detail="برای موقعیت خرید، حد ضرر باید پایین‌تر از ورود باشد.")
    if request.target <= request.entry:
        raise HTTPException(status_code=400, detail="حد سود باید بالاتر از قیمت ورود باشد.")
    # Prevent multiple simultaneous paper positions in the same symbol.
    existing_position = next(
        (p for p in PAPER_ACCOUNT["positions"].values() if p["symbol"] == symbol),
        None,
    )
    if existing_position is not None:
        raise HTTPException(
            status_code=409,
            detail=f"برای نماد {symbol} یک معامله باز با شناسه {existing_position['trade_id']} وجود دارد؛ ابتدا آن را ببندید.",
        )
    if len(PAPER_ACCOUNT["positions"]) >= settings.max_open_positions:
        raise HTTPException(status_code=400, detail="تعداد موقعیت‌های باز به سقف مجاز رسیده است.")

    current_open_risk = _paper_open_risk_toman()
    daily_realized_loss = _paper_daily_realized_loss_toman()
    remaining_open_risk = max(0.0, float(settings.max_open_risk_toman) - current_open_risk)
    remaining_daily_risk = max(
        0.0,
        float(settings.max_daily_loss_toman) - daily_realized_loss - current_open_risk,
    )
    risk_budget_before_safety = min(
        float(settings.max_risk_per_trade_toman),
        remaining_open_risk,
        remaining_daily_risk,
    )
    risk_budget = risk_budget_before_safety * PAPER_RISK_SAFETY_FACTOR
    fee_rate = PAPER_FEE_PERCENT_PER_SIDE / 100.0
    slippage_rate = PAPER_SLIPPAGE_BUFFER_PERCENT_ROUND_TRIP / 100.0
    risk_per_unit_including_costs = (
        request.entry - request.stop
        + (request.entry + request.stop) * fee_rate
        + (request.entry + request.stop) * slippage_rate / 2.0
    )
    cash_available = float(PAPER_ACCOUNT["cash_toman"])
    max_position_value = cash_available * PAPER_MAX_POSITION_EXPOSURE_PERCENT / 100.0
    if risk_budget <= 0 or cash_available <= 0:
        raise HTTPException(status_code=400, detail="سقف زیان روزانه/ریسک باز یا موجودی نقدی اجازه معامله جدید نمی‌دهد.")

    quantity_by_risk = risk_budget / risk_per_unit_including_costs
    quantity_by_cash = cash_available / (request.entry * (1.0 + fee_rate))
    quantity_by_exposure = max_position_value / request.entry
    quantity = min(quantity_by_risk, quantity_by_cash, quantity_by_exposure)
    quantity = math.floor(quantity * 10_000_000_000) / 10_000_000_000
    position_value = quantity * request.entry
    entry_fee = position_value * fee_rate
    planned_loss = quantity * risk_per_unit_including_costs
    if quantity <= 0 or position_value <= 0:
        raise HTTPException(status_code=400, detail="اندازه موقعیت با محدودیت‌های ریسک و نقدینگی قابل محاسبه نیست.")
    if position_value > max_position_value + 0.01 or position_value + entry_fee > cash_available + 0.01:
        raise HTTPException(status_code=400, detail="حجم پس از گرد کردن از سقف مواجهه یا نقدینگی عبور می‌کند.")
    if planned_loss > risk_budget + 0.01:
        raise HTTPException(status_code=400, detail="زیان برنامه‌ریزی‌شده از بودجه ریسک مجاز بیشتر است.")

    trade_id = str(PAPER_ACCOUNT["next_trade_id"])
    PAPER_ACCOUNT["next_trade_id"] += 1
    trade = {
        "trade_id": trade_id,
        "symbol": symbol,
        "side": "long",
        "entry": request.entry,
        "stop": request.stop,
        "target": request.target,
        "quantity": quantity,
        "position_value_toman": round(position_value, 2),
        "planned_loss_toman": round(planned_loss, 2),
        "risk_budget_before_safety_toman": round(risk_budget_before_safety, 2),
        "risk_safety_factor": PAPER_RISK_SAFETY_FACTOR,
        "fee_percent_per_side": PAPER_FEE_PERCENT_PER_SIDE,
        "slippage_buffer_percent_round_trip": PAPER_SLIPPAGE_BUFFER_PERCENT_ROUND_TRIP,
        "entry_fee_toman": round(entry_fee, 2),
        "opened_at": datetime.now(timezone.utc).isoformat(),
        "status": "open",
    }
    previous_cash = PAPER_ACCOUNT["cash_toman"]
    previous_next_trade_id = PAPER_ACCOUNT["next_trade_id"] - 1
    PAPER_ACCOUNT["cash_toman"] -= position_value + entry_fee
    PAPER_ACCOUNT["positions"][trade_id] = trade
    try:
        _persist_paper_account()
    except Exception as exc:
        # A failed database commit must not leave a phantom in-memory trade.
        PAPER_ACCOUNT["cash_toman"] = previous_cash
        PAPER_ACCOUNT["positions"].pop(trade_id, None)
        PAPER_ACCOUNT["next_trade_id"] = previous_next_trade_id
        raise HTTPException(
            status_code=503,
            detail="ذخیره معامله در PostgreSQL ناموفق بود؛ تغییرات حساب آزمایشی اعمال نشد.",
        ) from exc
    return {
        "opened": True,
        "trade": trade,
        "cash_remaining_toman": round(PAPER_ACCOUNT["cash_toman"], 2),
        "message": "معامله فقط در حساب آزمایشی ثبت شد؛ محدودیت ریسک، ضریب ایمنی، سقف مواجهه و هزینه تخمینی لحاظ شده‌اند. هیچ سفارشی به صرافی ارسال نشده است.",
        "live_trading_enabled": False,
    }

def _paper_candidate_entry_block_reason(item: dict[str, Any]) -> str | None:
    """Return the first explicit reason a live-market candidate cannot become a paper trade."""
    if not _paper_storage_is_durable():
        return "durable_postgresql_storage_unavailable"
    if _paper_symbol_cooldown_remaining_seconds(str(item.get("symbol", ""))) > 0:
        return "symbol_stop_loss_cooldown"
    if item.get("classification") != "multi_timeframe_watch_long":
        return "no_confirmed_multi_timeframe_long_setup"
    score = item.get("opportunity_score")
    if not isinstance(score, (int, float)) or not math.isfinite(float(score)):
        return "opportunity_score_missing_or_invalid"
    if float(score) < PAPER_AUTO_ENTRY_MIN_SCORE:
        return "opportunity_score_below_minimum"
    if item.get("timeframe_alignment_status") != "within_15m_skew_limit":
        return "timeframe_alignment_failed"
    if item.get("entry_price_alignment_status") != "aligned":
        return "entry_price_alignment_failed"
    persistence = item.get("pressure_persistence") or {}
    try:
        consecutive_buy_scans = int(persistence.get("consecutive_buy_scans", 0))
    except (TypeError, ValueError, OverflowError):
        consecutive_buy_scans = 0
    if item.get("orderbook_pressure") != "buy_side" or persistence.get("persistent_buy_pressure") is not True or consecutive_buy_scans < 3:
        return "persistent_buy_pressure_not_confirmed"
    try:
        estimated_cost = float(item.get("estimated_total_cost_percent"))
    except (TypeError, ValueError, OverflowError):
        return "estimated_total_cost_missing_or_invalid"
    if not math.isfinite(estimated_cost) or estimated_cost > PAPER_AUTO_MAX_ESTIMATED_COST_PERCENT:
        return "estimated_total_cost_above_maximum"
    technical = item.get("technical_analysis") or {}
    five, fifteen = technical.get("5m") or {}, technical.get("15m") or {}
    if any(frame.get("status") != "analyzed" or frame.get("setup") != "watch_long" for frame in (five, fifteen)):
        return "both_timeframes_not_watch_long"
    volume_ratio_15m = fifteen.get("volume_ratio_vs_20")
    if not isinstance(volume_ratio_15m, (int, float)) or not math.isfinite(float(volume_ratio_15m)):
        return "15m_volume_ratio_missing_or_invalid"
    if float(volume_ratio_15m) < 0.8:
        return "15m_volume_ratio_below_minimum"
    try:
        stop = max(float(five["suggested_stop_reference"]), float(fifteen["suggested_stop_reference"]))
        target = min(float(five["suggested_target_reference"]), float(fifteen["suggested_target_reference"]))
        entry = float(item["best_ask"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return "stop_target_or_entry_missing"
    if not all(math.isfinite(value) and value > 0 for value in (stop, target, entry)) or not stop < entry < target:
        return "invalid_stop_target_geometry"
    return None


async def _auto_open_paper_candidate_async(item: dict[str, Any]) -> dict[str, Any]:
    """Recheck a qualified candidate and return either a trade or an auditable rejection reason."""
    block_reason = _paper_candidate_entry_block_reason(item)
    if block_reason:
        return {"rejected_reason": block_reason}
    try:
        stop = max(
            float(item["technical_analysis"]["5m"]["suggested_stop_reference"]),
            float(item["technical_analysis"]["15m"]["suggested_stop_reference"]),
        )
        target = min(
            float(item["technical_analysis"]["5m"]["suggested_target_reference"]),
            float(item["technical_analysis"]["15m"]["suggested_target_reference"]),
        )
        original_entry = float(item["best_ask"])
        symbol = str(item["symbol"]).strip().upper()
    except (KeyError, TypeError, ValueError, OverflowError):
        return {"rejected_reason": "candidate_fields_changed_before_recheck"}
    try:
        fresh_book = await get_nobitex_orderbook(symbol)
    except (NobitexDataError, ValueError, httpx.HTTPError):
        return {"rejected_reason": "fresh_orderbook_unavailable"}
    fresh = analyze_orderbook(fresh_book)
    fresh_ask = fresh.get("best_ask")
    if fresh.get("status") != "observed" or not isinstance(fresh_ask, (int, float)) or not math.isfinite(float(fresh_ask)):
        return {"rejected_reason": "fresh_orderbook_invalid"}
    fresh_total_cost = float(fresh.get("spread_percent") or float("inf")) + (2 * PAPER_FEE_PERCENT_PER_SIDE) + PAPER_SLIPPAGE_BUFFER_PERCENT_ROUND_TRIP
    if fresh_total_cost > PAPER_AUTO_MAX_ESTIMATED_COST_PERCENT:
        return {"rejected_reason": "fresh_total_cost_above_maximum"}
    if float(fresh.get("min_side_notional_top10") or 0) < PAPER_AUTO_MIN_SIDE_DEPTH_TOMAN:
        return {"rejected_reason": "fresh_orderbook_depth_below_minimum"}
    drift = abs(float(fresh_ask) - original_entry) / original_entry * 100.0
    entry = float(fresh_ask)
    if drift > PAPER_AUTO_MAX_ENTRY_DRIFT_PERCENT:
        return {"rejected_reason": "fresh_entry_price_drift_above_maximum"}
    if not stop < entry < target:
        return {"rejected_reason": "fresh_price_outside_stop_target"}
    try:
        with PAPER_ACCOUNT_LOCK:
            result = _paper_open_locked(PaperOpenRequest(symbol=symbol, entry=entry, stop=stop, target=target))
        return {
            "trade": result["trade"],
            "entry_recheck_drift_percent": round(drift, 5),
            "classification": item.get("classification"),
            "opportunity_score": item.get("opportunity_score"),
            "live_trading_enabled": False,
        }
    except HTTPException as exc:
        return {
            "rejected_reason": "paper_risk_or_ledger_rejected",
            "rejection_status_code": exc.status_code,
        }


async def _automatic_scan_cycle() -> None:
    """Scan both IRT and USDT markets; only IRT-denominated candidates may auto-enter paper positions."""
    logger.warning("paper_scan_cycle_entered")
    lock_wait_started = time.monotonic()
    logger.warning("paper_scan_lock_waiting")
    async with PAPER_AUTO_SCAN_LOCK:
        lock_wait_seconds = time.monotonic() - lock_wait_started
        logger.warning("paper_scan_lock_acquired wait_seconds=%.3f", lock_wait_seconds)
        cycle_started = time.monotonic()
        PAPER_AUTO_SCAN_STATE["last_started_at"] = datetime.now(timezone.utc).isoformat()
        logger.warning("paper_scan_cycle_started quotes=IRT,USDT interval_seconds=%s", PAPER_AUTO_SCAN_INTERVAL_SECONDS)
        reports: dict[str, dict[str, Any]] = {}
        errors: dict[str, str] = {}

        # Keep each quote isolated: a temporary failure in one market must not hide
        # opportunities or diagnostics from the other market.
        for quote in ("IRT", "USDT"):
            quote_started = time.monotonic()
            logger.warning("paper_scan_market_started quote=%s", quote)
            try:
                reports[quote] = await scan_nobitex_opportunities(
                    quote=quote,
                    limit=20,
                    candle_limit=20,
                    countback=60,
                    max_spread_percent=0.5,
                    min_side_notional=(PAPER_AUTO_MIN_SIDE_DEPTH_TOMAN if quote == "IRT" else 0.0),
                    fee_percent_per_side=PAPER_FEE_PERCENT_PER_SIDE,
                    slippage_buffer_percent=PAPER_SLIPPAGE_BUFFER_PERCENT_ROUND_TRIP,
                    view="full",
                )
                report = reports[quote]
                logger.warning(
                    "paper_scan_market_completed quote=%s elapsed_seconds=%.1f observed=%s orderbook_candidates=%s technical=%s confirmed=%s",
                    quote,
                    time.monotonic() - quote_started,
                    report.get("observed_market_count"),
                    report.get("orderbook_candidate_count"),
                    report.get("technical_analysis_count"),
                    report.get("confirmed_multi_timeframe_watch_count"),
                )
            except Exception as exc:
                errors[quote] = str(exc)[:300]
                logger.exception("paper_scan_market_failed quote=%s elapsed_seconds=%.1f", quote, time.monotonic() - quote_started)

        # Binance is an independent global-market feed. Its failures are isolated
        # and it is strictly watch-only; it never opens paper or live positions.
        try:
            logger.warning("paper_binance_scan_started")
            binance_report = await asyncio.wait_for(
                scan_binance_opportunities(limit=10),
                timeout=90.0,
            )
            PAPER_AUTO_SCAN_STATE["last_binance_scan_summary"] = {
                "exchange": binance_report.get("exchange"),
                "market_type": binance_report.get("market_type"),
                "available_market_count": binance_report.get("available_market_count"),
                "observed_market_count": binance_report.get("observed_market_count"),
                "orderbook_candidate_count": binance_report.get("orderbook_candidate_count"),
                "technical_analysis_count": binance_report.get("technical_analysis_count"),
                "confirmed_multi_timeframe_watch_count": binance_report.get("confirmed_multi_timeframe_watch_count"),
                "request_error_count": binance_report.get("request_error_count"),
                "results": binance_report.get("results", [])[:10],
                "scanned_at": datetime.now(timezone.utc).isoformat(),
                "paper_auto_entry_enabled": False,
                "live_trading_enabled": False,
            }
            logger.warning(
                "paper_binance_scan_completed observed=%s candidates=%s technical=%s errors=%s",
                binance_report.get("observed_market_count"),
                binance_report.get("orderbook_candidate_count"),
                binance_report.get("technical_analysis_count"),
                binance_report.get("request_error_count"),
            )
        except Exception as exc:
            errors["Binance"] = str(exc)[:300]
            PAPER_AUTO_SCAN_STATE["last_binance_scan_error"] = str(exc)[:300]
            logger.exception("paper_binance_scan_failed error=%s", type(exc).__name__)
        else:
            PAPER_AUTO_SCAN_STATE["last_binance_scan_error"] = None

        # Binance USD-M perpetuals allow both directions. This scanner is separate
        # from Spot and uses a USD-denominated, persistent, 1x-only paper ledger.
        global_entries = []
        global_rejections: dict[str, int] = {}
        futures_provider = None
        try:
            try:
                futures_report = await asyncio.wait_for(
                    scan_bybit_futures_opportunities(limit=10), timeout=75.0
                )
                futures_provider = "bybit"
            except Exception as bybit_exc:
                logger.warning("paper_bybit_futures_unavailable error=%s detail=%s; trying Kraken", type(bybit_exc).__name__, str(bybit_exc)[:180])
                try:
                    futures_report = await asyncio.wait_for(
                        scan_kraken_futures_opportunities(limit=10), timeout=75.0
                    )
                    futures_provider = "kraken"
                except Exception as kraken_exc:
                    logger.warning("paper_kraken_futures_unavailable error=%s; trying Binance USD-M", type(kraken_exc).__name__)
                    futures_report = await asyncio.wait_for(
                        scan_binance_futures_opportunities(limit=10), timeout=75.0
                    )
                    futures_provider = "binance"
            PAPER_AUTO_SCAN_STATE["last_futures_scan_at"] = datetime.now(timezone.utc).isoformat()
            PAPER_AUTO_SCAN_STATE["last_futures_scan_summary"] = {
                "provider": futures_provider,
                "market_type": futures_report.get("market_type"),
                "quote_currency": futures_report.get("quote_currency"),
                "market_symbols": futures_report.get("market_symbols"),
                "spread_statistics": futures_report.get("spread_statistics"),
                "available_market_count": futures_report.get("available_market_count"),
                "observed_market_count": futures_report.get("observed_market_count"),
                "orderbook_candidate_count": futures_report.get("orderbook_candidate_count"),
                "technical_analysis_count": futures_report.get("technical_analysis_count"),
                "buy_watch_count": futures_report.get("buy_watch_count"),
                "sell_watch_count": futures_report.get("sell_watch_count"),
                "request_error_count": futures_report.get("request_error_count"),
                "results": futures_report.get("results", []),
                "scanned_at": datetime.now(timezone.utc).isoformat(),
            }
            logger.warning(
                "paper_global_futures_scan_completed provider=%s observed=%s candidates=%s technical=%s buy=%s sell=%s errors=%s",
                futures_provider, futures_report.get("observed_market_count"), futures_report.get("orderbook_candidate_count"),
                futures_report.get("technical_analysis_count"), futures_report.get("buy_watch_count"),
                futures_report.get("sell_watch_count"), futures_report.get("request_error_count"),
            )
            for item in futures_report.get("results", []):
                if item.get("classification") not in ("multi_timeframe_watch_long", "multi_timeframe_watch_short"):
                    continue
                if float(item.get("opportunity_score") or 0) < GLOBAL_PAPER_MIN_SCORE:
                    global_rejections["score_below_minimum"] = global_rejections.get("score_below_minimum", 0) + 1
                    continue
                if float(item.get("estimated_total_cost_percent") or 999) > GLOBAL_PAPER_MAX_COST_PERCENT:
                    global_rejections["estimated_cost_above_maximum"] = global_rejections.get("estimated_cost_above_maximum", 0) + 1
                    continue
                direction = item.get("trade_direction")
                side = "LONG" if direction == "BUY" else "SHORT"
                entry = float(item.get("best_ask") if side == "LONG" else item.get("best_bid") or 0)
                atr = float((item.get("technical_analysis", {}).get("15m") or {}).get("atr14") or 0)
                if entry <= 0 or atr <= 0:
                    global_rejections["invalid_entry_or_atr"] = global_rejections.get("invalid_entry_or_atr", 0) + 1
                    continue
                stop, target = (
                    (entry - 1.5 * atr, entry + 3.0 * atr)
                    if side == "LONG" else (entry + 1.5 * atr, entry - 3.0 * atr)
                )
                result = _open_global_paper_trade(
                    symbol=str(item["symbol"]), market=("bybit_linear" if futures_provider == "bybit" else "kraken_futures" if futures_provider == "kraken" else "binance_usdm"), side=side,
                    entry=entry, stop=stop, target=target,
                    score=float(item["opportunity_score"]), quote_currency=str(futures_report.get("quote_currency") or "USD"),
                    contract_type=str(item.get("contract_type") or "linear"),
                    contract_size=float(item.get("contract_size") or 1.0),
                )
                if result.get("trade"):
                    global_entries.append(result["trade"])
                    await _send_telegram_alert(
                        f"🌐 معامله آزمایشی جهانی باز شد: {item['symbol']} {side}\n"
                        f"ورود: {entry:.8g} | حد ضرر: {stop:.8g} | حد سود: {target:.8g}\n"
                        f"ارزش موقعیت: {result['trade']['notional_usd']:.2f} USD | ریسک: {result['trade']['planned_loss_usd']:.2f} USD\n"
                        "اهرم ۱×؛ فقط آزمایشی و بدون سفارش واقعی."
                    )
                    break
                reason = result.get("rejected_reason", "unknown")
                global_rejections[reason] = global_rejections.get(reason, 0) + 1
        except Exception as exc:
            errors["Global Futures"] = str(exc)[:300]
            PAPER_AUTO_SCAN_STATE["last_futures_scan_error"] = str(exc)[:300]
            logger.exception("paper_global_futures_scan_failed")
        else:
            PAPER_AUTO_SCAN_STATE["last_futures_scan_error"] = None

        # Forex and metals use a separate 30-minute cadence to respect the free
        # provider's daily credit budget. Missing API credentials are reported,
        # not treated as a failed crypto/Nobitex cycle.
        forex_due = True
        last_forex_raw = PAPER_AUTO_SCAN_STATE.get("last_forex_scan_at")
        if last_forex_raw:
            try:
                last_forex_at = datetime.fromisoformat(str(last_forex_raw).replace("Z", "+00:00"))
                if last_forex_at.tzinfo is None:
                    last_forex_at = last_forex_at.replace(tzinfo=timezone.utc)
                forex_due = (datetime.now(timezone.utc) - last_forex_at.astimezone(timezone.utc)).total_seconds() >= 1800
            except (TypeError, ValueError, OverflowError):
                forex_due = True
        if forex_due:
            PAPER_AUTO_SCAN_STATE["last_forex_scan_at"] = datetime.now(timezone.utc).isoformat()
            try:
                forex_report = await scan_forex_opportunities()
                PAPER_AUTO_SCAN_STATE["last_forex_scan_summary"] = {
                    "provider": forex_report.get("provider"),
                    "enabled": forex_report.get("enabled", True),
                    "reason": forex_report.get("reason"),
                    "symbols_scanned": forex_report.get("symbols_scanned", 0),
                    "buy_watch_count": forex_report.get("buy_watch_count", 0),
                    "sell_watch_count": forex_report.get("sell_watch_count", 0),
                    "results": forex_report.get("results", []),
                    "scanned_at": datetime.now(timezone.utc).isoformat(),
                    "paper_auto_entry_enabled": False,
                    "live_trading_enabled": False,
                }
                logger.warning(
                    "paper_forex_scan_completed enabled=%s symbols=%s buy=%s sell=%s",
                    forex_report.get("enabled", True),
                    forex_report.get("symbols_scanned", 0),
                    forex_report.get("buy_watch_count", 0),
                    forex_report.get("sell_watch_count", 0),
                )
            except Exception as exc:
                errors["Forex"] = str(exc)[:300]
                logger.exception("paper_forex_scan_failed")

        # If Twelve Data is configured, allow USD-quoted FX/metals to use the same
        # isolated global paper ledger. USD/JPY remains watch-only because its
        # quote currency is JPY and no FX conversion is configured.
        forex_summary_for_entries = PAPER_AUTO_SCAN_STATE.get("last_forex_scan_summary") or {}
        if not global_entries and forex_summary_for_entries.get("enabled", True):
            for item in forex_summary_for_entries.get("results", []):
                if item.get("classification") not in ("multi_timeframe_watch_long", "multi_timeframe_watch_short"):
                    continue
                symbol = str(item.get("symbol") or "")
                if symbol not in ("EUR/USD", "GBP/USD", "XAU/USD", "XAG/USD"):
                    global_rejections["unsupported_fx_quote_currency"] = global_rejections.get("unsupported_fx_quote_currency", 0) + 1
                    continue
                if float(item.get("opportunity_score") or 0) < 65.0:
                    continue
                quote = item.get("quote") or {}
                bid, ask = float(quote.get("bid") or 0), float(quote.get("ask") or 0)
                if bid <= 0 or ask <= bid:
                    global_rejections["fx_executable_bid_ask_unavailable"] = global_rejections.get("fx_executable_bid_ask_unavailable", 0) + 1
                    continue
                side = "LONG" if item.get("trade_direction") == "BUY" else "SHORT"
                entry = ask if side == "LONG" else bid
                atr = float((item.get("technical_analysis", {}).get("15m") or {}).get("atr14") or 0)
                if atr <= 0:
                    global_rejections["fx_atr_unavailable"] = global_rejections.get("fx_atr_unavailable", 0) + 1
                    continue
                stop, target = (
                    (entry - 1.5 * atr, entry + 3.0 * atr)
                    if side == "LONG" else (entry + 1.5 * atr, entry - 3.0 * atr)
                )
                result = _open_global_paper_trade(
                    symbol=symbol, market="twelve_data_fx", side=side,
                    entry=entry, stop=stop, target=target,
                    score=float(item["opportunity_score"]), quote_currency="USD",
                )
                if result.get("trade"):
                    global_entries.append(result["trade"])
                    await _send_telegram_alert(
                        f"🌐 معامله آزمایشی جهانی باز شد: {symbol} {side}\n"
                        f"ورود: {entry:.8g} | حد ضرر: {stop:.8g} | حد سود: {target:.8g}\n"
                        f"ارزش موقعیت: {result['trade']['notional_usd']:.2f} USD | ریسک: {result['trade']['planned_loss_usd']:.2f} USD\n"
                        "اهرم ۱×؛ فقط آزمایشی و بدون سفارش واقعی."
                    )
                    break
                reason = result.get("rejected_reason", "unknown")
                global_rejections[reason] = global_rejections.get(reason, 0) + 1

        PAPER_AUTO_SCAN_STATE["last_global_paper_entries"] = global_entries
        PAPER_AUTO_SCAN_STATE["last_global_paper_entry_diagnostics"] = {
            "opened_count": len(global_entries),
            "rejected_by_reason": global_rejections,
            "paper_account_currency": "USD",
            "paper_ledger_persistent": _paper_storage_is_durable(),
            "leverage": 1,
            "live_trading_enabled": False,
        }

        irt_report = reports.get("IRT")
        usdt_report = reports.get("USDT")
        usd_context = None
        try:
            usd_context = await get_usd_market_context()
            PAPER_AUTO_SCAN_STATE["last_usd_market_context"] = usd_context
        except Exception as exc:
            errors["USD context"] = str(exc)[:300]

        usdt_context = (
            (irt_report or {}).get("usdt_market_context")
            or (usdt_report or {}).get("usdt_market_context")
        )
        PAPER_AUTO_SCAN_STATE["last_usdt_market_context"] = usdt_context

        opened = []
        irt_candidates = (irt_report or {}).get("results", [])
        entry_diagnostics = {
            "candidate_count": len(irt_candidates),
            "precheck_eligible_count": 0,
            "fresh_orderbook_recheck_attempt_count": 0,
            "opened_count": 0,
            "rejected_by_reason": {},
            "automatic_entries_enabled": _paper_storage_is_durable(),
            "storage_mode": _storage_description(),
            "live_trading_enabled": False,
        }
        if irt_report is None:
            entry_diagnostics["rejected_by_reason"]["irt_market_scan_unavailable"] = 1
        elif not irt_candidates:
            entry_diagnostics["rejected_by_reason"]["no_irt_candidates_from_orderbook_scan"] = 1

        # Deliberately restrict automatic paper entries to IRT pairs. USDT-quoted
        # symbols need a separately validated USDT-to-toman valuation path first.
        for item in irt_candidates:
            block_reason = _paper_candidate_entry_block_reason(item)
            if block_reason:
                rejected = entry_diagnostics["rejected_by_reason"]
                rejected[block_reason] = rejected.get(block_reason, 0) + 1
                continue
            entry_diagnostics["precheck_eligible_count"] += 1
            entry_diagnostics["fresh_orderbook_recheck_attempt_count"] += 1
            result = await _auto_open_paper_candidate_async(item)
            if result.get("trade"):
                opened.append(result)
                trade = result["trade"]
                await _send_telegram_alert(
                    f"🟢 معامله آزمایشی جدید باز شد: {trade['symbol']}\\n"
                    f"ورود: {trade['entry']:,.8g}\\n"
                    f"حد ضرر: {trade['stop']:,.8g}\\n"
                    f"حد سود: {trade['target']:,.8g}\\n"
                    f"ارزش موقعیت: {trade['position_value_toman']:,.0f} تومان\\n"
                    f"ریسک برنامه‌ریزی‌شده: {trade['planned_loss_toman']:,.0f} تومان\\n"
                    f"امتیاز فرصت: {result.get('opportunity_score', 0):.2f}\\n"
                    f"شناسه معامله: {trade['trade_id']}\\n"
                    "⚠️ این معامله فقط آزمایشی است و سفارش واقعی ارسال نشده است."
                )
                break
            rejected = entry_diagnostics["rejected_by_reason"]
            reason = result.get("rejected_reason", "unknown_post_signal_rejection")
            rejected[reason] = rejected.get(reason, 0) + 1

        entry_diagnostics["opened_count"] = len(opened)
        PAPER_AUTO_SCAN_STATE["last_entry_diagnostics"] = entry_diagnostics

        all_results = []
        for quote, report in reports.items():
            for item in report.get("results", []):
                all_results.append({
                    **item,
                    "market_quote": quote,
                    "automatic_paper_entry_enabled_for_quote": quote == "IRT",
                })
        forex_summary = PAPER_AUTO_SCAN_STATE.get("last_forex_scan_summary") or {}
        for item in forex_summary.get("results", []):
            all_results.append({
                **item,
                "market_quote": "FX",
                "automatic_paper_entry_enabled_for_quote": False,
            })
        binance_summary = PAPER_AUTO_SCAN_STATE.get("last_binance_scan_summary") or {}
        for item in binance_summary.get("results", []):
            all_results.append({
                **item,
                "market_quote": "USDT",
                "market_provider": "binance",
                "automatic_paper_entry_enabled_for_quote": False,
            })

        def _sum_report_field(field: str) -> int:
            return sum(int(report.get(field) or 0) for report in reports.values())

        quote_summaries = {
            quote: {
                "available_market_count": report.get("available_market_count"),
                "observed_market_count": report.get("observed_market_count"),
                "orderbook_candidate_count": report.get("orderbook_candidate_count"),
                "technical_analysis_count": report.get("technical_analysis_count"),
                "confirmed_multi_timeframe_watch_count": report.get("confirmed_multi_timeframe_watch_count"),
                "technical_classification_counts": report.get("technical_classification_counts"),
                "auto_opened_count": len(opened) if quote == "IRT" else 0,
                "automatic_paper_entries_enabled": quote == "IRT",
            }
            for quote, report in reports.items()
        }

        PAPER_AUTO_SCAN_STATE["scan_count"] += 1
        PAPER_AUTO_SCAN_STATE["last_completed_at"] = datetime.now(timezone.utc).isoformat()
        error_text = "; ".join(f"{quote}: {message}" for quote, message in errors.items()) or None
        previous_error = PAPER_AUTO_SCAN_STATE.get("last_error")
        PAPER_AUTO_SCAN_STATE["last_error"] = error_text
        if error_text and error_text != previous_error:
            await _send_telegram_alert(f"⚠️ خطای پایش همراه‌تریدر:\\n{error_text}")
        PAPER_AUTO_SCAN_STATE["last_auto_opened_trades"] = opened
        top_candidate_results = []
        for quote in ("IRT", "USDT"):
            quote_items = [
                item for item in all_results if item.get("market_quote") == quote
            ]
            quote_items.sort(
                key=lambda item: (
                    item.get("opportunity_score") is not None,
                    float(item.get("opportunity_score") or -1),
                ),
                reverse=True,
            )
            top_candidate_results.extend(quote_items[:10])

        PAPER_AUTO_SCAN_STATE["last_top_candidates"] = [
            {
                "symbol": item.get("symbol"),
                "market_quote": item.get("market_quote"),
                "price_change_24h_toman": item.get("price_change_24h_toman"),
                "price_change_24h_percent": item.get("price_change_24h_percent"),
                "trend_24h": item.get("trend_24h"),
                "market_momentum_24h_status": item.get("market_momentum_24h_status"),
                "classification": item.get("classification"),
                "opportunity_score": item.get("opportunity_score"),
                "spread_percent": item.get("spread_percent"),
                "estimated_total_cost_percent": item.get("estimated_total_cost_percent"),
                "orderbook_pressure": item.get("orderbook_pressure"),
                "consecutive_buy_scans": (item.get("pressure_persistence") or {}).get("consecutive_buy_scans", 0),
                "timeframe_alignment_status": item.get("timeframe_alignment_status"),
                "entry_price_alignment_status": item.get("entry_price_alignment_status"),
                "usd_market_trend": (usd_context or {}).get("trend", "unknown"),
                "usdt_market_trend_24h": (usdt_context or {}).get("trend_24h", "unknown"),
            }
            for item in top_candidate_results
        ]
        PAPER_AUTO_SCAN_STATE["last_scan_summary"] = {
            "markets_scanned_by_quote": quote_summaries,
            "available_market_count": _sum_report_field("available_market_count"),
            "observed_market_count": _sum_report_field("observed_market_count"),
            "orderbook_candidate_count": _sum_report_field("orderbook_candidate_count"),
            "technical_analysis_count": _sum_report_field("technical_analysis_count"),
            "confirmed_multi_timeframe_watch_count": _sum_report_field("confirmed_multi_timeframe_watch_count"),
            "auto_opened_count": len(opened),
            "entry_diagnostics": entry_diagnostics,
            "usd_market_context": usd_context,
            "usdt_market_context": usdt_context,
            "scan_errors_by_quote": errors,
            "binance_futures": PAPER_AUTO_SCAN_STATE.get("last_futures_scan_summary"),
            "global_paper_entries": PAPER_AUTO_SCAN_STATE.get("last_global_paper_entry_diagnostics"),
            "note": "بازارهای IRT و USDT نوبیتکس، قراردادهای دائمی Binance و فارکس/فلزات در صورت تنظیم کلید داده پایش می‌شوند؛ دفتر جهانی مستقل و دلاری است و فقط معاملات آزمایشی ۱× ثبت می‌کند.",
        }
        scan_number = PAPER_AUTO_SCAN_STATE["scan_count"]
        logger.warning(
            "paper_scan_cycle_completed scan=%s elapsed_seconds=%.1f opened=%s candidates=%s errors=%s",
            scan_number,
            time.monotonic() - cycle_started,
            len(opened),
            entry_diagnostics["candidate_count"],
            errors,
        )
        if scan_number == 1 or scan_number % 5 == 0 or opened or errors:
            logger.warning(
                "paper_scan_diagnostics scan=%s markets=%s entries=%s errors=%s",
                scan_number,
                quote_summaries,
                entry_diagnostics,
                errors,
            )


async def _paper_auto_scan_loop():
    """Keep the scanner alive after transient cycle failures; cancellation still shuts it down."""
    logger.warning("paper_scan_worker_loop_started interval_seconds=%s", PAPER_AUTO_SCAN_INTERVAL_SECONDS)
    while True:
        try:
            await _automatic_scan_cycle()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error_text = f"scan_worker: {type(exc).__name__}: {exc}"[:300]
            PAPER_AUTO_SCAN_STATE["last_error"] = error_text
            PAPER_AUTO_SCAN_STATE["last_worker_error_at"] = datetime.now(timezone.utc).isoformat()
            logger.exception("paper_scan_worker_cycle_failed error=%s", error_text)
            await _send_telegram_alert(
                f"⚠️ خطای حلقه اسکن همراه‌تریدر؛ تلاش بعدی ادامه می‌یابد:\\n{error_text}"
            )
        await asyncio.sleep(PAPER_AUTO_SCAN_INTERVAL_SECONDS)


@app.get("/paper/automation/status")
def paper_automation_status():
    return {
        **PAPER_AUTO_SCAN_STATE,
        "worker_running": PAPER_AUTO_SCAN_TASK is not None and not PAPER_AUTO_SCAN_TASK.done(),
        "mode": "paper",
        "automatic_market_scanning": True,
        "global_markets_scanned": ["Binance USD-M perpetual futures", "Twelve Data FX/metals when configured"],
        "global_paper_ledger_currency": "USD",
        "global_paper_ledger_persistent": _paper_storage_is_durable(),
        "automatic_paper_entries": _paper_storage_is_durable(),
        "paper_entry_block_reason": None if _paper_storage_is_durable() else "durable_postgresql_storage_required",
        "entry_policy": {
            "minimum_score": PAPER_AUTO_ENTRY_MIN_SCORE,
            "required_classification": "multi_timeframe_watch_long",
            "required_consecutive_buy_scans": 3,
            "maximum_entry_drift_percent": PAPER_AUTO_MAX_ENTRY_DRIFT_PERCENT,
            "maximum_estimated_total_cost_percent": PAPER_AUTO_MAX_ESTIMATED_COST_PERCENT,
            "minimum_top10_depth_toman": PAPER_AUTO_MIN_SIDE_DEPTH_TOMAN,
            "maximum_new_entries_per_scan": 1,
            "stop_loss_symbol_cooldown_seconds": PAPER_AUTO_STOP_LOSS_COOLDOWN_SECONDS,
        },
        "live_trading_enabled": False,
        "note": "اسکن بازار ادامه دارد؛ ورود آزمایشی فقط با ذخیره‌سازی دائمی PostgreSQL فعال می‌شود. توقف سرویس رایگان Render اجرای زمان‌بندی را متوقف می‌کند.",
    }


@app.post("/paper/close/{trade_id}", dependencies=[Depends(require_paper_api_token)])
def paper_close(trade_id: str, request: PaperCloseRequest):
    with PAPER_ACCOUNT_LOCK:
        return _paper_close_locked(trade_id, request)


def _paper_close_locked(trade_id: str, request: PaperCloseRequest):
    trade = PAPER_ACCOUNT["positions"].get(trade_id)
    if trade is None:
        raise HTTPException(status_code=404, detail="معامله باز با این شناسه پیدا نشد.")
    closed = _close_paper_position(trade_id, request.exit_price, "manual")
    return {
        "closed": True,
        "trade": closed,
        "cash_toman": round(PAPER_ACCOUNT["cash_toman"], 2),
        "message": "معامله در دفتر آزمایشی بسته شد؛ سود/زیان خالص با کسر کارمزد ورود و خروج و هزینه تخمینی لغزش قیمت محاسبه شده است.",
        "live_trading_enabled": False,
    }

