# OPENLIQ — Cross-Exchange Liquidation Terminal

This repository contains the OPENLIQ live liquidation dashboard and collector.

## Quick start in GitHub Codespaces

The source bundle is stored as `openliq-source.zip` in this repository. In the Codespaces terminal:

```bash
unzip -o openliq-source.zip
cd liquidation-live-feed
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
pytest -q
bash run_linux.sh
```

Then open forwarded port **8765** in the Codespaces Ports panel.

On Windows, use PowerShell, create/activate a virtual environment, install requirements, run `pytest -q`, then execute `./run_windows.ps1`.

## Data and limitations

- Public exchange feeds; no exchange API keys are required.
- Bybit linear perpetual liquidation stream.
- Binance USD-M all-market force-order stream (largest reported order per symbol per one-second interval; not every liquidation).
- OKX SWAP liquidation-orders stream (exchange warns that it is not a complete total).
- Raw source messages and normalized observations are stored separately in SQLite.
- Exchange event coverage differs; do not interpret combined counts as a complete market-wide total.
- This is a research data terminal, not a trading signal.

## Hosting

The collector must run continuously to accumulate data. A temporary Codespace is suitable for verification and short collection sessions, not guaranteed 24/7 operation. Persist the SQLite database on durable storage before using a hosted deployment for long-term data collection.

See the full project README inside `liquidation-live-feed/README.md`.
