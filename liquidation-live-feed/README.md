# OPENLIQ — BTC Perpetual Liquidation Terminal

OPENLIQ is a self-hosted, BTC-only liquidation tape and research archive. The web application collects BTC perpetual liquidation reports from:

1. **Bybit** — native `allLiquidation.BTCUSDT` public WebSocket topic.
2. **Binance USD-M** — native `btcusdt@forceOrder` public WebSocket stream.
3. **OKX** — native `liquidation-orders` SWAP channel; only `BTC-USDT-SWAP` details are retained.
4. **Hyperliquid** — BTC-PERP liquidation fills from the **Ironflow indexed feed**, not a native Hyperliquid global liquidation endpoint.

No exchange API keys are required. Hyperliquid's third-party keyless stream is also unauthenticated, but it has its own access limits and delay described below.

## Important Hyperliquid source distinction

Hyperliquid's official public WebSocket `userEvents`, `userFills`, and `userNonFundingLedgerUpdates` subscriptions require a wallet address. These are account-scoped feeds, not a public market-wide liquidation stream. The official fill schema marks liquidation fills and includes the liquidated account, mark price, and method, but does not expose a network-wide subscription.

To include market-wide Hyperliquid BTC liquidations, OPENLIQ uses Ironflow's indexed BTC-PERP stream:

- Stream: `https://api.ironflow.sh/v1/liquidations/stream?market=BTC`
- No API key required for one concurrent stream per public IP.
- The no-key stream is documented as approximately **60 seconds delayed**.
- Ironflow sends individual liquidation fills over Server-Sent Events (SSE).
- OPENLIQ stores each fill row, its raw provider payload, and the provider's SSE event ID. The last ID is persisted to SQLite and sent as `Last-Event-ID` after reconnects.
- A single liquidated wallet can have several fills with the same transaction hash. These are execution/fill rows, not necessarily separate account-liquidation events. Group by liquidated address and transaction hash when calculating unique liquidation events.
- Hyperliquid `sell` closing fills are classified as long liquidations; `buy` closing fills as short liquidations. This is based on the liquidated account's closing-fill side.
- Hyperliquid execution notional is calculated as `price × size` and labelled `USD`; it is not mixed with Binance USDT/USDC amounts.

The Hyperliquid row source is labelled **HYPERLIQUID · IRONFLOW** in the dashboard so it cannot be mistaken for a native exchange liquidation WebSocket.

Official and provider references:

- Hyperliquid WebSocket: <https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket>
- Hyperliquid WebSocket subscriptions and user-scoped liquidation types: <https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket/subscriptions>
- Hyperliquid historical fill archive: <https://hyperliquid.gitbook.io/hyperliquid-docs/historical-data>
- Ironflow liquidation data and keyless live stream: <https://ironflow.sh/guides/hyperliquid-liquidation-data>

## BTC-only capture and historic rows

The collector subscribes to BTC only. The API, activity chart, dashboard table, summary metrics, and CSV export also enforce the BTC-only filter. This is not just a browser-side filter.

If the SQLite database was used by the previous all-market build, old altcoin rows are **preserved** in the database, but they are hidden from every default OPENLIQ dashboard/API/CSV view. The health endpoint reports how many legacy non-BTC rows are hidden. They are not deleted.

Venue-native contract IDs remain visible in the table:

| Source | Native BTC market | Internal key | Size unit |
|---|---|---|---|
| Bybit | `BTCUSDT` | `BTCUSDT` | Exchange-reported quantity |
| Binance USD-M | `BTCUSDT` | `BTCUSDT` | BTC base units (`z`, filled quantity) |
| OKX | `BTC-USDT-SWAP` | `BTCUSDT` | Contracts |
| Hyperliquid | `BTC-PERP` | `BTCUSDT` | BTC |

## Source coverage and caveats

| Source | What OPENLIQ receives | Limitation |
|---|---|---|
| Bybit | Native BTCUSDT all-liquidation topic | Public WebSocket feed; reported size unit is preserved as supplied. |
| Binance USD-M | Native BTCUSDT force-order stream | Binance publishes at most the largest liquidation order for the symbol in each one-second interval. This is not every liquidation. |
| OKX | BTC-USDT-SWAP details from the SWAP liquidation-orders channel | OKX says the feed does not represent the total number of liquidations; update order is not guaranteed chronological. |
| Hyperliquid | Indexed BTC-PERP liquidation fills through Ironflow | Third-party index, not Hyperliquid's native global feed; keyless stream is approximately 60 seconds delayed and one stream per public IP. Fill rows can split a single liquidation. |

Do not sum the four report counts as a complete market-wide liquidation count. The venues have different coverage, and one account liquidation may create several fill rows. No cross-exchange deduplication is attempted.

### Price, side and notional fields

- **Bybit:** `p` is retained as bankruptcy price; it is not presented as execution price.
- **Binance:** filled base quantity (`z`) and average execution price (`ap`) are kept separately. Their product is reported quote notional. Long/short is inferred from forced-order direction because the current public force-order schema does not provide a position-side field.
- **OKX:** `sz` remains in contracts and `bkPx` is retained as mark price. Contract size is not converted to BTC/USD without instrument contract metadata. Hedge-mode position side is used directly; net-mode side is inferred from order direction.
- **Hyperliquid:** `price` and `size` are the liquidation fill execution price and BTC size. Their product is shown as USD notional. `sell` closes a long; `buy` closes a short. Each fill row retains address and hash inside the raw event JSON.

The application preserves raw JSON for audit. It does not infer liquidation levels for positions that have not been liquidated.

## Run in GitHub Codespaces

From this project directory:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m pytest -v
bash run_linux.sh
```

The dashboard listens on `0.0.0.0:8765`. Open the **Ports** tab and launch forwarded port **8765**.

The included `run_linux.sh` installs the requirements and starts Uvicorn automatically. Keep one server process running against the SQLite database. Stop it with `Ctrl+C`.

## Windows PowerShell

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m pytest -v
.\run_windows.ps1
```

## Data archive and configuration

Default SQLite database:

```text
data/liquidations.sqlite3
```

Set `LIQ_DB_PATH` to use a different persistent location. Set `LIQ_AUTOSTART=0` to serve the website/API without starting collectors (useful for UI tests). The default is to start all four BTC data-source sessions automatically.

The SQLite database contains:

- `raw_frames` — raw exchange/provider JSON frames received by the collectors.
- `liquidations` — normalized fill/report rows.
- `connection_events` — connection and feed diagnostics.
- `provider_cursors` — persisted Hyperliquid provider SSE ID for reconnect recovery.

### Optional Discord channel delivery

OPENLIQ can post newly collected BTC liquidation reports through a Discord **incoming webhook**. This is a one-way message relay, not a full Discord bot: it cannot receive commands or listen to Discord messages.

Set `OPENLIQ_DISCORD_WEBHOOK_URL` in the server environment to a Discord HTTPS webhook URL. Keep the URL secret; do not commit it to GitHub or place it in a source file. The Oracle deployment reads it from `/etc/openliq/discord.env`; see [the deployment guide](../deploy/README.md#4-connect-a-discord-channel).

When configured, the existing FastAPI process starts one optional sender task. It reads new BTC rows from the same SQLite database as the collector, batches up to 10 report embeds per Discord message, and stores its delivery cursor in `discord_delivery_state`. On first activation it skips the existing archive and begins with subsequently recorded rows; after restart it resumes from the saved cursor. It never starts a second market collector.

The message preserves source-specific units and price labels. Hyperliquid embeds identify the Ironflow indexed feed and its approximate 60-second delay. A small crash window after Discord accepts a message but before the SQLite cursor is saved may result in a repeated batch; each report includes its OPENLIQ ID.

To verify a webhook from the application directory after setting the variable:

```bash
python discord_webhook.py --test
```

The relay is disabled when the environment variable is absent. Current delivery status and the sender's own heartbeat are included in `GET /api/health` under `discord_webhook`. Source connection heartbeats are written every 30 seconds (Hyperliquid is checked through SSE transport activity and its socket read timeout); a quiet liquidation market is not treated as an outage. A stale or disconnected source triggers a Discord `DATA UNAVAILABLE` alert. **All liquidation-report posting pauses if any one of the four source connections is unhealthy**; events already captured from working sources are held in SQLite and are forwarded only after all four connections recover. A `DATA RESTORED` alert announces recovery, and the queued reports retain their original event timestamps.

For a separate alert when the entire VM or app goes offline, configure the free UptimeRobot monitor described in [the Deplexo deployment guide](../deploy/README.md#free-unattended-discord-relay-on-deplexo). The public `GET /api/uptime` endpoint returns HTTP 200 only when the database, all four source connections and the Discord sender heartbeat are healthy; otherwise it returns HTTP 503.

### Lightweight always-on Discord hosting

For a strict no-card hosting attempt, the repository root includes `deplexo.yaml`, which selects `Dockerfile.deplexo` and the lightweight `openliq_hosted_runtime.py`. This profile runs the existing BTC collector, Discord relay, SQLite on `/data`, and health endpoints using only `aiohttp` and `websockets`; it deliberately does not run the full FastAPI dashboard. It is designed around Deplexo's small Free limits (0.25 shared CPU, 128 MB RAM, 250 MB disk and 100 GB monthly transfer). It does not place trades.

The lightweight host keeps delivered normalized events/raw frames for 14 days locally, and preserves undelivered rows until Discord delivery. The Discord channel is the long-term message history. Its `GET /api/uptime` returns HTTP 200 only when the database, all four exchange sessions and the Discord sender heartbeat are healthy; otherwise it returns HTTP 503 for UptimeRobot. `GET /live` only verifies that the HTTP process can respond.

Deplexo Free has no uptime guarantee and its data volume is not replicated. Use an independent UptimeRobot monitor and keep your own backup of any data that must not be lost. Full limits and exact steps are in [the Deplexo deployment guide](../deploy/README.md#free-unattended-discord-relay-on-deplexo).

### Read-only API

- `GET /api/health` — BTC event counts, exchange/provider states, Discord sender status, and count of legacy non-BTC rows hidden from the UI.
- `GET /api/uptime` — strict HTTP 200/503 health endpoint for independent uptime monitoring.
- `GET /api/summary` — BTC report counts and source-separated notional summaries.
- `GET /api/events?symbol=BTCUSDT&exchange=hyperliquid&side=LONG` — recent BTC reports/fills.
- `GET /api/activity?minutes=60` — per-minute BTC rows, separated by source.
- `GET /api/symbols` — BTCUSDT only when observations exist.
- `GET /api/export.csv` — all normalized BTC rows; optional `exchange` and `side` filters.
- `WS /ws/live` — live normalized BTC rows and periodic source-health packets.

Run one web-app instance / one Uvicorn worker against a database. Multiple instances may create duplicate collector processes or provider streams.

## Tests and live verification

```bash
python -m pytest -v
node --check static/app.js
```

Tests cover BTC-only venue filtering, Hyperliquid fill normalization, side classification, quote-notional calculations, SQLite persistence, hidden legacy altcoin rows, CSV filtering, dashboard routes, the browser WebSocket endpoint, Discord URL validation, event formatting, BTC-only batching, delivery-cursor persistence, source outage/recovery transitions, sender heartbeats, the strict uptime endpoint, lightweight hosted health reporting and retention that preserves undelivered Discord rows. They do not prove that public exchange/provider connectivity is available from every Codespace region or that no live events are missed. Confirm each source state and the Discord relay status in the dashboard and `/api/health` after launch.

## Hosting

Codespaces is suitable for testing and temporary collection, not guaranteed 24/7 archiving. A continuous collector needs an always-on process and durable storage for SQLite. Do not expose the forwarded website publicly unless you accept that anyone with the URL can read its dashboard and API endpoints.

## Project layout

```text
liquidation-live-feed/
├── liq_collector.py          # shared schema, normalizers and SQLite writer
├── market_collector.py       # BTC-only Bybit, Binance, OKX and Hyperliquid-index sessions
├── web_app.py                # FastAPI BTC-only routes and browser WebSocket
├── discord_webhook.py        # optional Discord incoming-webhook delivery worker
├── openliq_hosted_runtime.py # lightweight collector + Discord + health runtime
├── Dockerfile.deplexo       # slim container build for no-card free hosting
├── static/
│   ├── index.html
│   ├── styles.css
│   └── app.js
├── tests/                   # unit tests, including the Discord relay
├── requirements.txt
├── run_linux.sh
├── run_windows.ps1
└── data/                     # SQLite archive, created on first launch
```
