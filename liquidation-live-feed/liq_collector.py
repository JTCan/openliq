#!/usr/bin/env python3
"""Record public BTC perpetual-futures liquidation feeds from Bybit, Binance and OKX.

No API keys, trading permissions, or paid services are used. Raw WebSocket messages
are preserved in SQLite alongside one normalized row per reported liquidation detail.

The web terminal is BTCUSDT-only. Exchange feeds are not equivalent or
complete liquidation data; the Hyperliquid leg is a third-party indexed feed.
See README.md before using the records for research.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import random
import sqlite3
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

from websockets.asyncio.client import connect

LOG = logging.getLogger("liq_collector")

BYBIT_URL = "wss://stream.bybit.com/v5/public/linear"
BINANCE_URL = "wss://fstream.binance.com/market/ws/{stream}"
OKX_URL = "wss://ws.okx.com/ws/v5/public"


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def as_text(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(Decimal(str(value)))
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        return None


def as_int(value: Any, fallback: int | None = None) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return fallback


def to_okx_inst_id(symbol: str) -> str:
    """Map a simple BASEQUOTE symbol (BTCUSDT) to OKX's BASE-QUOTE-SWAP form."""
    if symbol.endswith("USDT") and len(symbol) > 4:
        return f"{symbol[:-4]}-USDT-SWAP"
    if symbol.endswith("USDC") and len(symbol) > 4:
        return f"{symbol[:-4]}-USDC-SWAP"
    raise ValueError(f"Cannot derive an OKX swap instrument from {symbol!r}; use a BASEUSDT/BASEUSDC symbol")


def _event(
    *, exchange: str, symbol: str, native_symbol: str, event_ts_ms: int | None,
    received_ts_ms: int, liquidated_position_side: str, order_side: str | None,
    exchange_side: str | None, size_raw: Any, size_unit: str,
    bankruptcy_price: Any = None, liquidation_mark_price: Any = None,
    avg_execution_price: Any = None, quote_notional: float | None = None,
    quote_currency: str | None = None, classification_method: str, event_json: Any,
) -> dict[str, Any]:
    return {
        "exchange": exchange,
        "symbol": symbol,
        "native_symbol": native_symbol,
        "market_type": "linear_perpetual",
        "event_ts_ms": event_ts_ms,
        "received_ts_ms": received_ts_ms,
        "liquidated_position_side": liquidated_position_side,
        "order_side": order_side,
        "exchange_side": exchange_side,
        "size_raw": as_text(size_raw),
        "size_value": as_float(size_raw),
        "size_unit": size_unit,
        "bankruptcy_price": as_float(bankruptcy_price),
        "liquidation_mark_price": as_float(liquidation_mark_price),
        "avg_execution_price": as_float(avg_execution_price),
        "quote_notional": quote_notional,
        "quote_currency": quote_currency,
        "classification_method": classification_method,
        "event_json": json.dumps(event_json, separators=(",", ":"), ensure_ascii=False),
    }


def normalize_bybit(payload: dict[str, Any], symbol: str, received_ms: int) -> list[dict[str, Any]]:
    """Normalize Bybit allLiquidation.{symbol} messages.

    Bybit's S field is documented as position side: Buy=long liquidated,
    Sell=short liquidated. Its p field is bankruptcy price, not execution price.
    """
    rows: list[dict[str, Any]] = []
    data = payload.get("data") or []
    if isinstance(data, dict):
        data = [data]
    for item in data if isinstance(data, list) else []:
        native = str(item.get("s") or payload.get("topic", "").split(".")[-1]).upper()
        if native != symbol.upper():
            continue
        raw_side = str(item.get("S", "")).capitalize()
        pos_side = {"Buy": "LONG", "Sell": "SHORT"}.get(raw_side, "UNKNOWN")
        rows.append(_event(
            exchange="bybit", symbol=symbol.upper(), native_symbol=native,
            event_ts_ms=as_int(item.get("T"), as_int(payload.get("ts"))),
            received_ts_ms=received_ms,
            liquidated_position_side=pos_side, order_side=None, exchange_side=raw_side or None,
            size_raw=item.get("v"), size_unit="exchange_reported_size_unit",
            bankruptcy_price=item.get("p"),
            classification_method="bybit_documented_position_side_field",
            event_json=item,
        ))
    return rows


def normalize_binance(payload: dict[str, Any], symbol: str, received_ms: int) -> list[dict[str, Any]]:
    """Normalize a Binance USD-M forceOrder event for one requested symbol."""
    body = payload.get("data", payload)
    if not isinstance(body, dict):
        return []
    order = body.get("o")
    if not isinstance(order, dict):
        return []
    native = str(order.get("s", "")).upper()
    if native != symbol.upper():
        return []

    order_side = str(order.get("S", "")).upper()
    # Binance's current post-CM-migration `ps` field is a pair symbol, not
    # a position-side field. The public forceOrder payload does not provide
    # an explicit LONG/SHORT position side, so classify from the forced
    # order direction and preserve the raw payload for audit.
    if order_side == "SELL":
        pos_side = "LONG"
        method = "inferred_from_binance_liquidation_order_side"
    elif order_side == "BUY":
        pos_side = "SHORT"
        method = "inferred_from_binance_liquidation_order_side"
    else:
        pos_side = "UNKNOWN"
        method = "unclassified_binance_side"

    executed_qty = order.get("z")
    avg_price = as_float(order.get("ap"))
    qty_value = as_float(executed_qty)
    quote_notional = qty_value * avg_price if qty_value is not None and avg_price is not None else None
    return [_event(
        exchange="binance", symbol=symbol.upper(), native_symbol=native,
        event_ts_ms=as_int(order.get("T"), as_int(body.get("E"), as_int(body.get("T")))),
        received_ts_ms=received_ms,
        liquidated_position_side=pos_side, order_side=order_side or None,
        exchange_side=order_side or None,
        size_raw=executed_qty, size_unit="base_asset_units_usdm",
        avg_execution_price=avg_price,
        quote_notional=quote_notional,
        quote_currency=("USDC" if symbol.upper().endswith("USDC") else "USDT"),
        classification_method=method, event_json=order,
    )]


def normalize_hyperliquid(payload: dict[str, Any], symbol: str, received_ms: int) -> list[dict[str, Any]]:
    """Normalize one indexed Hyperliquid BTC-PERP liquidation fill.

    Hyperliquid's native public API exposes liquidation fills per wallet, not as
    a global liquidation stream. OPENLIQ therefore receives this feed from the
    third-party Ironflow index. A sell closing fill liquidates a long; a buy
    closing fill liquidates a short. Rows remain fill-level observations: one
    wallet liquidation can be split across multiple fills with the same hash.
    """
    data = payload.get("data", payload)
    if not isinstance(data, dict):
        return []
    market = str(data.get("market") or data.get("coin") or "").upper()
    if market not in {"BTC", "BTC-PERP", "BTC/USDC", "BTC-USDC-PERP"}:
        return []
    raw_side = str(data.get("side") or "").lower()
    if raw_side == "sell":
        position_side = "LONG"
    elif raw_side == "buy":
        position_side = "SHORT"
    else:
        position_side = "UNKNOWN"
    price = as_float(data.get("price") or data.get("px"))
    size = as_float(data.get("size") or data.get("sz"))
    notional = price * size if price is not None and size is not None else None
    event_json = dict(data)
    event_json["source_provider"] = "ironflow"
    if payload.get("sse_id") is not None:
        event_json["provider_event_id"] = payload["sse_id"]
    if payload.get("sse_event") is not None:
        event_json["provider_event"] = payload["sse_event"]
    return [_event(
        exchange="hyperliquid", symbol="BTCUSDT", native_symbol="BTC-PERP",
        event_ts_ms=as_int(data.get("timestamp"), as_int(data.get("time"))),
        received_ts_ms=received_ms,
        liquidated_position_side=position_side,
        order_side=raw_side.upper() if raw_side else None,
        exchange_side=raw_side or None,
        size_raw=data.get("size", data.get("sz")), size_unit="BTC",
        avg_execution_price=price, quote_notional=notional, quote_currency="USD",
        classification_method="hyperliquid_liquidated_wallet_closing_fill_side",
        event_json=event_json,
    )]


def normalize_okx(payload: dict[str, Any], symbol: str, received_ms: int) -> list[dict[str, Any]]:
    """Normalize OKX liquidation-orders messages for a single BTC/USDT swap."""
    wanted_inst = to_okx_inst_id(symbol).upper()
    rows: list[dict[str, Any]] = []
    data = payload.get("data") or []
    if not isinstance(data, list):
        return rows
    for instrument in data:
        if not isinstance(instrument, dict):
            continue
        native = str(instrument.get("instId", "")).upper()
        if native != wanted_inst:
            continue
        details = instrument.get("details") or []
        if not isinstance(details, list):
            continue
        for detail in details:
            if not isinstance(detail, dict):
                continue
            raw_pos_side = str(detail.get("posSide", "")).lower()
            order_side = str(detail.get("side", "")).upper()
            if raw_pos_side == "long":
                pos_side, method = "LONG", "okx_position_side_field"
            elif raw_pos_side == "short":
                pos_side, method = "SHORT", "okx_position_side_field"
            elif raw_pos_side == "net" and order_side == "SELL":
                pos_side, method = "LONG", "inferred_from_okx_net_order_side"
            elif raw_pos_side == "net" and order_side == "BUY":
                pos_side, method = "SHORT", "inferred_from_okx_net_order_side"
            else:
                pos_side, method = "UNKNOWN", "unclassified_okx_position_side"
            rows.append(_event(
                exchange="okx", symbol=symbol.upper(), native_symbol=native,
                event_ts_ms=as_int(detail.get("ts")), received_ts_ms=received_ms,
                liquidated_position_side=pos_side, order_side=order_side or None,
                exchange_side=order_side or None,
                size_raw=detail.get("sz"), size_unit="contracts",
                liquidation_mark_price=detail.get("bkPx"),
                classification_method=method,
                event_json={"instrument": instrument, "detail": detail},
            ))
    return rows


SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_frames (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_ts_ms INTEGER NOT NULL,
    exchange TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS liquidations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    raw_frame_id INTEGER NOT NULL REFERENCES raw_frames(id),
    exchange TEXT NOT NULL,
    symbol TEXT NOT NULL,
    native_symbol TEXT NOT NULL,
    market_type TEXT NOT NULL,
    event_ts_ms INTEGER,
    received_ts_ms INTEGER NOT NULL,
    liquidated_position_side TEXT NOT NULL,
    order_side TEXT,
    exchange_side TEXT,
    size_raw TEXT,
    size_value REAL,
    size_unit TEXT NOT NULL,
    bankruptcy_price REAL,
    liquidation_mark_price REAL,
    avg_execution_price REAL,
    quote_notional REAL,
    quote_currency TEXT,
    classification_method TEXT NOT NULL,
    event_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_cursors (
    provider TEXT PRIMARY KEY,
    last_event_id TEXT NOT NULL,
    updated_ts_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS connection_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp_ms INTEGER NOT NULL,
    exchange TEXT NOT NULL,
    event TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_liquidations_symbol_time
    ON liquidations(symbol, event_ts_ms);
CREATE INDEX IF NOT EXISTS idx_liquidations_exchange_time
    ON liquidations(exchange, event_ts_ms);
CREATE INDEX IF NOT EXISTS idx_liquidations_event_time
    ON liquidations(event_ts_ms DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_raw_frames_exchange_time
    ON raw_frames(exchange, received_ts_ms);
"""


async def sqlite_writer(queue: asyncio.Queue, database: Path) -> None:
    database.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(database)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(SCHEMA)
    db.commit()
    pending = 0
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                if pending:
                    db.commit()
                    pending = 0
                continue

            try:
                if item is None:
                    db.commit()
                    return
                if item["kind"] == "status":
                    db.execute(
                        "INSERT INTO connection_events(timestamp_ms,exchange,event,endpoint,detail) VALUES(?,?,?,?,?)",
                        (item["timestamp_ms"], item["exchange"], item["event"], item["endpoint"], item.get("detail")),
                    )
                elif item["kind"] == "cursor":
                    db.execute(
                        "INSERT INTO provider_cursors(provider,last_event_id,updated_ts_ms) VALUES(?,?,?) "
                        "ON CONFLICT(provider) DO UPDATE SET last_event_id=excluded.last_event_id, updated_ts_ms=excluded.updated_ts_ms",
                        (item["provider"], item["last_event_id"], item["updated_ts_ms"]),
                    )
                elif item["kind"] == "frame":
                    cur = db.execute(
                        "INSERT INTO raw_frames(received_ts_ms,exchange,endpoint,payload_json) VALUES(?,?,?,?)",
                        (item["received_ts_ms"], item["exchange"], item["endpoint"], item["payload_json"]),
                    )
                    frame_id = cur.lastrowid
                    for event in item["events"]:
                        db.execute(
                            """INSERT INTO liquidations(
                                raw_frame_id,exchange,symbol,native_symbol,market_type,event_ts_ms,
                                received_ts_ms,liquidated_position_side,order_side,exchange_side,
                                size_raw,size_value,size_unit,bankruptcy_price,liquidation_mark_price,
                                avg_execution_price,quote_notional,quote_currency,classification_method,event_json
                            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (
                                frame_id, event["exchange"], event["symbol"], event["native_symbol"],
                                event["market_type"], event["event_ts_ms"], event["received_ts_ms"],
                                event["liquidated_position_side"], event["order_side"], event["exchange_side"],
                                event["size_raw"], event["size_value"], event["size_unit"],
                                event["bankruptcy_price"], event["liquidation_mark_price"],
                                event["avg_execution_price"], event["quote_notional"], event["quote_currency"],
                                event["classification_method"], event["event_json"],
                            ),
                        )
                pending += 1
                if pending >= 200:
                    db.commit()
                    pending = 0
            finally:
                queue.task_done()
    finally:
        db.commit()
        db.close()


async def queue_status(queue: asyncio.Queue, exchange: str, event: str, endpoint: str, detail: str | None = None) -> None:
    await queue.put({
        "kind": "status", "timestamp_ms": now_ms(), "exchange": exchange,
        "event": event, "endpoint": endpoint, "detail": detail,
    })


async def save_frame(
    queue: asyncio.Queue, exchange: str, endpoint: str, raw: str,
    parser: Callable[[dict[str, Any], str, int], list[dict[str, Any]]], symbol: str,
) -> None:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return
    if not isinstance(payload, dict):
        return
    received = now_ms()
    if (payload.get("success") is False or payload.get("event") == "error"
            or payload.get("code") not in (None, "0", 0)
            or payload.get("retCode") not in (None, "0", 0)):

        await queue.put({
            "kind": "status", "timestamp_ms": received, "exchange": exchange,
            "event": "subscription_or_feed_error", "endpoint": endpoint,
            "detail": json.dumps(payload, separators=(",", ":"), ensure_ascii=False),
        })
        raise ConnectionError(f"{exchange} reported a subscription/feed error")
    events = parser(payload, symbol, received)
    store_empty = os.getenv("LIQ_STORE_EMPTY_RAW_FRAMES", "1").strip().lower() not in {"0", "false", "no"}
    if not events and not store_empty:
        return
    await queue.put({
        "kind": "frame", "received_ts_ms": received, "exchange": exchange,
        "endpoint": endpoint, "payload_json": json.dumps(payload, separators=(",", ":"), ensure_ascii=False),
        "events": events,
    })


async def _bybit_pinger(ws: Any) -> None:
    while True:
        await asyncio.sleep(20)
        await ws.send(json.dumps({"op": "ping"}))


async def _okx_pinger(ws: Any) -> None:
    while True:
        await asyncio.sleep(20)
        await ws.send("ping")


async def bybit_session(queue: asyncio.Queue, symbol: str) -> None:
    endpoint = BYBIT_URL
    async with connect(endpoint, ping_interval=20, ping_timeout=20, open_timeout=15, close_timeout=10, max_size=4 * 1024 * 1024) as ws:
        await ws.send(json.dumps({"op": "subscribe", "args": [f"allLiquidation.{symbol}"]}))
        await queue_status(queue, "bybit", "connected_subscribing", endpoint, f"allLiquidation.{symbol}")
        pinger = asyncio.create_task(_bybit_pinger(ws))
        try:
            async for raw in ws:
                await save_frame(queue, "bybit", endpoint, raw, normalize_bybit, symbol)
        finally:
            pinger.cancel()
            await asyncio.gather(pinger, return_exceptions=True)


async def binance_session(queue: asyncio.Queue, symbol: str) -> None:
    stream = f"{symbol.lower()}@forceOrder"
    endpoint = BINANCE_URL.format(stream=stream)
    async with connect(endpoint, ping_interval=20, ping_timeout=20, open_timeout=15, close_timeout=10, max_size=4 * 1024 * 1024) as ws:
        await queue_status(queue, "binance", "connected", endpoint, stream)
        async for raw in ws:
            await save_frame(queue, "binance", endpoint, raw, normalize_binance, symbol)


async def okx_session(queue: asyncio.Queue, symbol: str) -> None:
    endpoint = OKX_URL
    inst_id = to_okx_inst_id(symbol)
    async with connect(endpoint, ping_interval=20, ping_timeout=20, open_timeout=15, close_timeout=10, max_size=4 * 1024 * 1024) as ws:
        await ws.send(json.dumps({
            "op": "subscribe",
            "args": [{"channel": "liquidation-orders", "instType": "SWAP"}],
        }))
        await queue_status(queue, "okx", "connected_subscribing", endpoint, f"liquidation-orders SWAP; filter={inst_id}")
        pinger = asyncio.create_task(_okx_pinger(ws))
        try:
            async for raw in ws:
                if raw == "pong":
                    continue
                await save_frame(queue, "okx", endpoint, raw, normalize_okx, symbol)
        finally:
            pinger.cancel()
            await asyncio.gather(pinger, return_exceptions=True)


async def wait_or_stop(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


async def supervise(exchange: str, endpoint: str, session: Callable[[], Any], queue: asyncio.Queue, stop: asyncio.Event) -> None:
    attempt = 0
    while not stop.is_set():
        try:
            await session()
            if stop.is_set():
                break
            raise ConnectionError("WebSocket session ended")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # reconnect independently; do not stop the other exchanges
            attempt += 1
            detail = f"{type(exc).__name__}: {exc}"
            LOG.warning("%s connection failed: %s", exchange, detail)
            await queue_status(queue, exchange, "disconnected_or_error", endpoint, detail)
            delay = min(60.0, 2 ** min(attempt - 1, 6))
            delay *= random.uniform(0.85, 1.15)
            await wait_or_stop(stop, delay)
        else:
            attempt = 0


async def run_collector(symbol: str, exchanges: set[str], database: Path) -> None:
    queue: asyncio.Queue = asyncio.Queue(maxsize=20_000)
    writer = asyncio.create_task(sqlite_writer(queue, database), name="sqlite-writer")
    stop = asyncio.Event()
    sessions: dict[str, tuple[str, Callable[[], Any]]] = {
        "bybit": (BYBIT_URL, lambda: bybit_session(queue, symbol)),
        "binance": (BINANCE_URL.format(stream=f"{symbol.lower()}@forceOrder"), lambda: binance_session(queue, symbol)),
        "okx": (OKX_URL, lambda: okx_session(queue, symbol)),
    }
    tasks = [
        asyncio.create_task(supervise(name, sessions[name][0], sessions[name][1], queue, stop), name=f"{name}-collector")
        for name in sorted(exchanges)
    ]
    LOG.info("Collecting %s liquidations from %s into %s", symbol, ", ".join(sorted(exchanges)), database)
    LOG.info("Press Ctrl+C to stop. Raw WebSocket frames and normalized event rows are saved in SQLite.")
    try:
        await asyncio.gather(*tasks)
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await queue.put(None)
        await writer


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Free public exchange liquidation collector")
    parser.add_argument("--symbol", default="BTCUSDT", help="Perpetual symbol, e.g. BTCUSDT (default: BTCUSDT)")
    parser.add_argument("--exchanges", default="bybit,binance,okx", help="Comma-separated subset: bybit,binance,okx")
    parser.add_argument("--database", default="data/liquidations.sqlite3", help="SQLite database path")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args()
    args.symbol = args.symbol.upper().strip()
    if args.symbol != "BTCUSDT":
        parser.error("This OPENLIQ build is BTCUSDT-only. Use --symbol BTCUSDT.")
    args.exchanges = {name.strip().lower() for name in args.exchanges.split(",") if name.strip()}
    allowed = {"bybit", "binance", "okx"}
    if not args.exchanges or not args.exchanges <= allowed:
        parser.error("--exchanges must contain one or more of bybit,binance,okx")
    try:
        to_okx_inst_id(args.symbol)
    except ValueError as exc:
        parser.error(str(exc))
    args.database = Path(args.database)
    return args


def main() -> None:
    args = parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(run_collector(args.symbol, args.exchanges, args.database))
    except KeyboardInterrupt:
        LOG.info("Stopped by user; database is closed cleanly.")


if __name__ == "__main__":
    main()
