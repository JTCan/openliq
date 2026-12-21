"""BTC-only public liquidation collectors for Bybit, Binance USD-M, OKX and Hyperliquid.

Hyperliquid does not publish a public market-wide liquidation WebSocket. Its
native liquidation event APIs are account-address scoped. OPENLIQ therefore
uses Ironflow's public, keyless indexed SSE stream for BTC-PERP, explicitly
labeled as a third-party source with an approximately 60-second delay.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import aiohttp
from websockets.asyncio.client import connect

from liq_collector import (
    BINANCE_URL,
    BYBIT_URL,
    OKX_URL,
    SCHEMA,
    normalize_binance,
    normalize_bybit,
    normalize_hyperliquid,
    normalize_okx,
    now_ms,
    queue_status,
    save_frame,
    sqlite_writer,
)

LOG = logging.getLogger("market_collector")
BTC_SYMBOL = "BTCUSDT"
OKX_BTC_INST_ID = "BTC-USDT-SWAP"
BINANCE_BTC_ENDPOINT = BINANCE_URL.format(stream="btcusdt@forceOrder")
IRONFLOW_BTC_STREAM = "https://api.ironflow.sh/v1/liquidations/stream?market=BTC"


def normalize_bybit_market(payload: dict[str, Any], _symbol: str, received_ms: int) -> list[dict[str, Any]]:
    """Normalize only Bybit BTCUSDT linear perpetual liquidation messages."""
    return normalize_bybit(payload, BTC_SYMBOL, received_ms)


def normalize_binance_market(payload: dict[str, Any], _symbol: str, received_ms: int) -> list[dict[str, Any]]:
    """Normalize only Binance USD-M BTCUSDT force-order messages."""
    body = payload.get("data", payload)
    if not isinstance(body, dict):
        return []
    order = body.get("o")
    if not isinstance(order, dict) or str(order.get("s") or "").upper() != BTC_SYMBOL:
        return []
    symbol_type = payload.get("st", body.get("st"))
    if symbol_type not in (None, 1, "1"):
        return []
    return normalize_binance(payload, BTC_SYMBOL, received_ms)


def normalize_okx_market(payload: dict[str, Any], _symbol: str, received_ms: int) -> list[dict[str, Any]]:
    """Normalize only OKX BTC-USDT-SWAP liquidation details."""
    data = payload.get("data") or []
    if not isinstance(data, list):
        return []
    btc_data = [
        item for item in data
        if isinstance(item, dict) and str(item.get("instId") or "").upper() == OKX_BTC_INST_ID
    ]
    if not btc_data:
        return []
    filtered_payload = dict(payload)
    filtered_payload["data"] = btc_data
    return normalize_okx(filtered_payload, BTC_SYMBOL, received_ms)


async def save_okx_btc_frame(queue: asyncio.Queue, endpoint: str, raw: str) -> None:
    """Discard non-BTC SWAP frames before any archival or normalization."""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return
    if not isinstance(payload, dict):
        return
    data = payload.get("data")
    if isinstance(data, list):
        btc_data = [
            item for item in data
            if isinstance(item, dict) and str(item.get("instId") or "").upper() == OKX_BTC_INST_ID
        ]
        if not btc_data:
            if payload.get("event") == "error" or payload.get("code") not in (None, "0", 0):
                await queue_status(queue, "okx", "subscription_or_feed_error", endpoint, json.dumps(payload, separators=(",", ":")))
                raise ConnectionError("OKX reported a BTC SWAP subscription/feed error")
            return
        payload = dict(payload)
        payload["data"] = btc_data
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    await save_frame(queue, "okx", endpoint, raw, normalize_okx_market, BTC_SYMBOL)


async def _ping_bybit(ws: Any) -> None:
    while True:
        await asyncio.sleep(20)
        await ws.send(json.dumps({"op": "ping"}))


async def _ping_okx(ws: Any) -> None:
    while True:
        await asyncio.sleep(20)
        await ws.send("ping")


async def _connection_heartbeat(
    queue: asyncio.Queue, exchange: str, endpoint: str, detail: str
) -> None:
    """Persist a session heartbeat even when the market has no liquidation events."""
    while True:
        await asyncio.sleep(30)
        await queue_status(
            queue, exchange, "connected", endpoint,
            f"Connection heartbeat: {detail}",
        )


async def bybit_btc_session(queue: asyncio.Queue) -> None:
    endpoint = BYBIT_URL
    async with connect(endpoint, ping_interval=20, ping_timeout=20, open_timeout=20, close_timeout=10, max_size=4 * 1024 * 1024) as ws:
        topic = f"allLiquidation.{BTC_SYMBOL}"
        await ws.send(json.dumps({"op": "subscribe", "args": [topic]}))
        await queue_status(queue, "bybit", "connected_subscribing", endpoint, f"BTC-only subscription: {topic}")
        pinger = asyncio.create_task(_ping_bybit(ws))
        heartbeat = asyncio.create_task(
            _connection_heartbeat(queue, "bybit", endpoint, "Bybit BTCUSDT liquidation WebSocket alive")
        )
        try:
            async for raw in ws:
                await save_frame(queue, "bybit", endpoint, raw, normalize_bybit_market, BTC_SYMBOL)
        finally:
            pinger.cancel()
            heartbeat.cancel()
            await asyncio.gather(pinger, heartbeat, return_exceptions=True)


async def binance_btc_session(queue: asyncio.Queue) -> None:
    endpoint = BINANCE_BTC_ENDPOINT
    async with connect(endpoint, ping_interval=20, ping_timeout=20, open_timeout=20, close_timeout=10, max_size=4 * 1024 * 1024) as ws:
        await queue_status(queue, "binance", "connected", endpoint, "BTCUSDT-only USD-M forceOrder stream; Binance publishes at most the largest event per symbol per one-second interval.")
        heartbeat = asyncio.create_task(
            _connection_heartbeat(queue, "binance", endpoint, "Binance BTCUSDT USD-M WebSocket alive")
        )
        try:
            async for raw in ws:
                await save_frame(queue, "binance", endpoint, raw, normalize_binance_market, BTC_SYMBOL)
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)


async def okx_btc_session(queue: asyncio.Queue) -> None:
    endpoint = OKX_URL
    async with connect(endpoint, ping_interval=20, ping_timeout=20, open_timeout=20, close_timeout=10, max_size=4 * 1024 * 1024) as ws:
        await ws.send(json.dumps({
            "op": "subscribe",
            "args": [{"channel": "liquidation-orders", "instType": "SWAP"}],
        }))
        await queue_status(queue, "okx", "connected_subscribing", endpoint, "SWAP liquidation-orders; only BTC-USDT-SWAP messages are retained. OKX says this is not a total liquidation count.")
        pinger = asyncio.create_task(_ping_okx(ws))
        heartbeat = asyncio.create_task(
            _connection_heartbeat(queue, "okx", endpoint, "OKX BTC-USDT-SWAP WebSocket alive")
        )
        try:
            async for raw in ws:
                if raw == "pong":
                    continue
                await save_okx_btc_frame(queue, endpoint, raw)
        finally:
            pinger.cancel()
            heartbeat.cancel()
            await asyncio.gather(pinger, heartbeat, return_exceptions=True)


def load_provider_cursor(database: Path, provider: str) -> str | None:
    """Read the saved SSE cursor so reconnects/restarts can resume without replay duplicates."""
    import sqlite3

    database.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(database, timeout=5)
    try:
        table = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='provider_cursors'").fetchone()
        if not table:
            db.executescript(SCHEMA)
        row = db.execute("SELECT last_event_id FROM provider_cursors WHERE provider=?", (provider,)).fetchone()
        db.commit()
        return str(row[0]) if row and row[0] else None
    finally:
        db.close()


async def hyperliquid_btc_session(queue: asyncio.Queue, database: Path) -> None:
    """Consume indexed Hyperliquid BTC liquidation fills via keyless SSE.

    The provider documents this no-key stream as about 60 seconds delayed and
    limited to one concurrent stream per public IP. Provider event IDs are
    persisted and sent back as Last-Event-ID when reconnecting.
    """
    endpoint = IRONFLOW_BTC_STREAM
    last_event_id = load_provider_cursor(database, "ironflow_hyperliquid_btc")
    headers = {"Accept": "text/event-stream", "Cache-Control": "no-cache", "User-Agent": "OPENLIQ-BTC-Research/1.0"}
    if last_event_id:
        headers["Last-Event-ID"] = last_event_id
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=120)

    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async with session.get(endpoint) as response:
            response.raise_for_status()
            await queue_status(
                queue, "hyperliquid", "connected", endpoint,
                "Ironflow indexed BTC-PERP liquidation fills · third-party source · keyless stream is approximately 60 seconds delayed.",
            )
            sse_id: str | None = None
            sse_event = "message"
            data_lines: list[str] = []
            last_heartbeat_at = asyncio.get_running_loop().time()

            async for raw_line in response.content:
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                # SSE comment/keepalive lines count as transport activity, even if no
                # liquidation fills occur. The socket read timeout handles a dead stream.
                current_loop_time = asyncio.get_running_loop().time()
                if current_loop_time - last_heartbeat_at >= 30:
                    await queue_status(
                        queue, "hyperliquid", "connected", endpoint,
                        "Ironflow SSE transport heartbeat received; this is a third-party indexed feed.",
                    )
                    last_heartbeat_at = current_loop_time
                if not line:
                    if sse_event == "reconnect":
                        raise ConnectionError("Ironflow requested an SSE reconnect")
                    if data_lines and sse_event == "liquidation":
                        raw_data = "\n".join(data_lines)
                        try:
                            liquidation = json.loads(raw_data)
                        except json.JSONDecodeError:
                            LOG.warning("Ignoring invalid JSON from Hyperliquid liquidation provider")
                        else:
                            wrapper = {
                                "provider": "ironflow",
                                "sse_id": sse_id,
                                "sse_event": sse_event,
                                "data": liquidation,
                            }
                            raw = json.dumps(wrapper, separators=(",", ":"), ensure_ascii=False)
                            await save_frame(queue, "hyperliquid", endpoint, raw, normalize_hyperliquid, BTC_SYMBOL)
                            if sse_id:
                                await queue.put({
                                    "kind": "cursor", "provider": "ironflow_hyperliquid_btc",
                                    "last_event_id": sse_id, "updated_ts_ms": now_ms(),
                                })
                                last_event_id = sse_id
                    sse_id = None
                    sse_event = "message"
                    data_lines = []
                    continue
                if line.startswith(":"):
                    continue
                field, separator, value = line.partition(":")
                if not separator:
                    value = ""
                elif value.startswith(" "):
                    value = value[1:]
                if field == "id":
                    sse_id = value
                elif field == "event":
                    sse_event = value or "message"
                elif field == "data":
                    data_lines.append(value)

    raise ConnectionError("Ironflow SSE stream ended")


async def run_market_collector(database: Path) -> None:
    cursor = load_provider_cursor(database, "ironflow_hyperliquid_btc")
    LOG.info("Starting BTC-only liquidation capture; Hyperliquid provider cursor=%s", cursor or "none")
    queue: asyncio.Queue = asyncio.Queue(maxsize=20_000)
    writer = asyncio.create_task(sqlite_writer(queue, database), name="sqlite-writer")
    stop = asyncio.Event()
    sessions = {
        "bybit": (BYBIT_URL, lambda: bybit_btc_session(queue)),
        "binance": (BINANCE_BTC_ENDPOINT, lambda: binance_btc_session(queue)),
        "okx": (OKX_URL, lambda: okx_btc_session(queue)),
        "hyperliquid": (IRONFLOW_BTC_STREAM, lambda: hyperliquid_btc_session(queue, database)),
    }

    async def supervise(name: str, endpoint: str, session) -> None:
        attempt = 0
        while not stop.is_set():
            try:
                await session()
                if stop.is_set():
                    break
                raise ConnectionError("Feed session ended")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                attempt += 1
                detail = f"{type(exc).__name__}: {exc}"
                LOG.warning("%s collector error: %s", name, detail)
                await queue_status(queue, name, "disconnected_or_error", endpoint, detail)
                delay = min(60.0, 2 ** min(attempt - 1, 6))
                try:
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass

    tasks = [
        asyncio.create_task(supervise(name, endpoint, factory), name=f"{name}-collector")
        for name, (endpoint, factory) in sessions.items()
    ]
    LOG.info("Collecting BTCUSDT perpetual liquidations from Bybit, Binance USD-M, OKX and Hyperliquid index")
    try:
        await asyncio.gather(*tasks)
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await queue.put(None)
        await writer
