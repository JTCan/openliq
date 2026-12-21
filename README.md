# OPENLIQ — Cross-Exchange Liquidation Terminal

OPENLIQ is a research dashboard and collector for public liquidation feeds from Bybit, Binance USD-M and OKX SWAP markets.

## Add the application bundle

The GitHub connector used to initialize this repository cannot attach a binary ZIP file directly. Download the verified **OPENLIQ project ZIP** from the ChatGPT conversation and upload it to this repository's root using **Add file → Upload files**. Name it exactly:

```text
openliq-source.zip
```

Do not upload the ZIP inside a subfolder.

## Launch in GitHub Codespaces

After uploading `openliq-source.zip`:

1. Open **Code → Codespaces → Create codespace on main**.
2. In the Codespaces terminal, run:

```bash
unzip -o openliq-source.zip
cd liquidation-live-feed
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
pytest -q
bash run_linux.sh
```

3. Open the **Ports** tab and open forwarded port **8765**.

The dashboard and collector start together. The SQLite database is written under `liquidation-live-feed/data/`.

## Windows

Extract the ZIP, open PowerShell in `liquidation-live-feed`, then run:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
pytest -q
.\run_windows.ps1
```

## Exchange coverage and interpretation

- **Bybit:** public linear-perpetual liquidation stream. The collector discovers eligible instruments and subscribes in batches.
- **Binance USD-M:** public all-market force-order stream. Binance only publishes the largest liquidation order per symbol per one-second interval; this is not every liquidation.
- **OKX:** public SWAP liquidation-orders channel. OKX warns that the feed does not represent the total number of liquidations.

Each exchange's native units and price semantics are preserved in the raw message archive. Per-exchange totals are shown separately; combined values must not be interpreted as a complete market-wide liquidation total.

## Important operating limits

- No exchange API keys are required.
- A Codespace is intended for initial verification and short collection sessions, not guaranteed uninterrupted 24/7 collection.
- Stop the process with Ctrl+C.
- Before long-term capture, move the collector to an always-on host with durable storage and back up the SQLite database.
- The application is a research data terminal, not a trading signal or investment recommendation.
