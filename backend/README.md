# Hamrah-trader backend foundation

This is an early server-side foundation for the crypto scanner.

## Safety mode

- Paper trading only. No live order placement or withdrawal code exists.
- Nobitex market data is read-only.
- Ramzinex market data endpoints are provisional read-only adapters based on a community-maintained API reference. The official documentation URL is https://ramzinex.com/exchange/apidocs/apidoc.html; it was not accessible to automated verification during this change. Confirm the current schema, pair IDs, units, and rate limits against the exchange's official docs before relying on this feed.
- No exchange API keys are needed for public market-data calls.
- Never put exchange credentials in this repository, frontend JavaScript, or chat.
- GitHub Pages cannot host the always-on backend; deploy this API separately.
- The container image runs as a non-root user and binds to the platform-provided port.
- This is not yet a production-hardened public trading service. Before exposing it publicly, add authentication/rate limiting as appropriate, monitoring, and an operator-controlled shutdown procedure.

## Endpoints

- `GET /health` — service status and safety mode.
- `GET /risk/limits` — configured risk limits.
- `POST /risk/size` — paper position sizing.
- `GET /market/nobitex/{symbol}` — read-only Nobitex order book, e.g. `BTCIRT`.
- `GET /scan/nobitex/{symbol}` — top-of-book spread and order-book imbalance metrics.
- `GET /market/ramzinex/pairs` — provisional public pair list.
- `GET /market/ramzinex/{pair_id}` — provisional public order book.
- `GET /scan/ramzinex/{pair_id}` — top-of-book spread and order-book imbalance metrics.
- `GET /exchanges/status` — adapter status and safety mode.
- `GET /paper/automation/status` — autonomous market-scan and paper-entry worker status, last scan summary, and safety gates.
- `GET /paper/dashboard` — consolidated read-only live dashboard: automation heartbeat, position monitor, account balances, open positions, realized P&L, and recent closed trades.

The read-only `/paper/dashboard` endpoint combines the scanner, monitor, account, and journal into one response so an operator does not need to query several endpoints. Telegram notifications are supported for new automatic paper entries and monitored exits when the private Telegram environment variables are configured. The on-service autonomous worker starts with the API, scans the full Nobitex IRT market every 60 seconds by default, analyzes the top 20 candidates on closed 5m/15m candles, and exposes its heartbeat at `/paper/automation/status`. It may open at most one paper position per scan cycle, and only after both timeframes, volume, three consecutive buy-pressure observations, price alignment, spread/depth, estimated costs, a fresh order-book recheck, and the account risk limits pass. It never submits exchange orders. A candidate that fails any gate remains watch-only. The worker and pressure history are in process memory; a restart resets their scan history. A sleeping/free hosting instance stops scanning until it wakes. For continuous uptime, use an always-on host or an external scheduler; this repository does not silently create a paid service.

The Nobitex adapter converts IRT quoted prices from rial to toman. Ramzinex quote units remain raw until pair metadata is verified. Do not compare prices across exchanges until both quote currencies and units have been normalized.

## Run locally

Requires Python 3.11+.

```bash
cd backend
python -m venv .venv
# Windows:
.venv\\Scripts\\activate
# macOS/Linux:
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000/docs

## Run with Docker

From the repository root:

```bash
docker build -t hamrah-trader-api ./backend
docker run --rm -p 8000:8000 hamrah-trader-api
```

Then check http://127.0.0.1:8000/health and http://127.0.0.1:8000/docs.

The container defaults to `TRADING_MODE=paper`; the application refuses any other mode. No exchange credentials are required or supported by this foundation.

This is a development foundation, not a production trading system. Do not connect real funds.


### Telegram mobile notifications

Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` as private Render environment variables to receive immediate Telegram alerts when an automatic paper trade opens or a monitored position closes. Check `GET /paper/notifications/status`; send a test using authenticated `POST /paper/notifications/test`. The bot must first be created with Telegram's BotFather and the recipient must start a chat with it. Never commit the bot token. Notifications are best-effort and do not affect trade execution.