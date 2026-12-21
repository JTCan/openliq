# OPENLIQ — BTC Perpetual Liquidation Terminal

OPENLIQ is a BTC-only liquidation tape, live dashboard and research archive.

## Data sources

1. **Bybit** — native BTCUSDT all-liquidation public WebSocket topic.
2. **Binance USD-M** — native BTCUSDT force-order public WebSocket stream. Binance publishes at most the largest liquidation order per symbol per one-second interval, not every liquidation.
3. **OKX** — native SWAP liquidation-orders channel; BTC-USDT-SWAP details are retained. OKX warns the stream is not a complete total.
4. **Hyperliquid** — BTC-PERP liquidation fills through the third-party Ironflow indexed SSE feed. Its no-key tier is approximately 60 seconds delayed; it is not a native Hyperliquid global liquidation WebSocket.

No exchange API keys are required. These feeds have different coverage and reporting semantics. Do not sum their rows as a complete market-wide liquidation census. Read the application README for field meanings, source limitations and test details.

## Run in GitHub Codespaces

Open this repository in Codespaces. In the terminal:

```bash
cd /workspaces/openliq/liquidation-live-feed
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m pytest -v
bash run_linux.sh
```

Open forwarded port **8765** from the Ports panel. The collector starts with the FastAPI application and writes SQLite data to the application's data directory by default.

## Discord channel delivery

OPENLIQ supports an optional one-way Discord incoming webhook. When configured with the secret `OPENLIQ_DISCORD_WEBHOOK_URL` environment variable, it forwards newly stored BTC reports from the existing SQLite database. It does not create a Discord bot account or accept slash commands. See the [deployment guide](deploy/README.md#4-connect-a-discord-channel) for secret setup and testing.

## Free always-on Discord relay option

A minimal Deplexo profile is included for the Discord-first use case. It runs the BTC collectors, Discord sender, SQLite database on the platform's `/data` volume, and health endpoints; it intentionally omits the full dashboard to fit a very small free container. See [the Deplexo deployment guide](deploy/README.md#free-unattended-discord-relay-on-deplexo) for the limits and setup steps. Deplexo's Free plan has no uptime guarantee, so use the separate UptimeRobot monitor documented there.

## Permanent public deployment

For an always-on host with persistent SQLite storage, see [deploy/README.md](deploy/README.md). It documents an Oracle Cloud Always Free Ubuntu ARM deployment, including important idle-instance reclamation and account-verification limitations. Always Free is not a guaranteed 24/7 production service.

## Project contents

- `liquidation-live-feed/` — FastAPI website, browser dashboard, BTC-only multi-source collector, SQLite writer, optional Discord relay, lightweight Deplexo runtime and tests.
- `deploy/` — systemd service and Ubuntu installation guide for Oracle Cloud deployment.

## Security and data handling

The dashboard's read-only API and CSV export are public when the website is publicly hosted. Do not commit SQLite databases, wallet credentials, SSH private keys, or runtime data. The included .gitignore excludes local virtual environments, environment/secret files, caches and SQLite database files.

OPENLIQ is a research data terminal, not a trading signal or investment recommendation.
