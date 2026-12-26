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

The scanner reports observed spread and top-10-level volume imbalance only. It does not generate a buy/sell recommendation. The Nobitex adapter converts IRT quoted prices from rial to toman. Ramzinex quote units remain raw until pair metadata is verified. Do not compare prices across exchanges until both quote currencies and units have been normalized.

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
