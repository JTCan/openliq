"""BTC-only FastAPI web application for the OPENLIQ liquidation terminal."""
from __future__ import annotations

import asyncio
import csv
import io
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from market_collector import run_market_collector
from discord_webhook import discord_delivery_health, run_discord_webhook_worker, valid_webhook_url

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
DB_PATH = Path(os.getenv("LIQ_DB_PATH", str(ROOT / "data" / "liquidations.sqlite3"))).expanduser().resolve()
EXCHANGES = ("bybit", "binance", "okx", "hyperliquid")
BTC_FILTER = "symbol = 'BTCUSDT'"


def db_connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=3)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=3000")
    return connection


def query_rows(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    db = db_connect()
    try:
        return [dict(row) for row in db.execute(sql, params).fetchall()]
    finally:
        db.close()


def query_one(sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    db = db_connect()
    try:
        row = db.execute(sql, params).fetchone()
        return dict(row) if row else None
    finally:
        db.close()


def connection_health() -> list[dict[str, Any]]:
    now = int(time.time() * 1000)
    try:
        rows = query_rows(
            """
            SELECT e.exchange, e.event, e.timestamp_ms AS status_ts_ms, e.detail,
                   (SELECT MAX(r.received_ts_ms) FROM raw_frames r WHERE r.exchange=e.exchange) AS last_frame_ms,
                   (SELECT COUNT(*) FROM liquidations l WHERE l.exchange=e.exchange AND l.symbol='BTCUSDT') AS stored_events
            FROM connection_events e
            WHERE e.id=(SELECT MAX(e2.id) FROM connection_events e2 WHERE e2.exchange=e.exchange)
            ORDER BY e.exchange
            """
        )
        by_exchange = {row["exchange"]: row for row in rows}
        results = []
        for exchange in EXCHANGES:
            row = by_exchange.get(exchange)
            if not row:
                results.append({"exchange": exchange, "state": "starting", "detail": "Waiting for collector startup", "last_frame_ms": None, "stored_events": 0})
                continue
            last_frame = row.get("last_frame_ms")
            age_s = (now - last_frame) / 1000 if last_frame else None
            status_ts = row.get("status_ts_ms")
            status_age_s = (now - status_ts) / 1000 if status_ts else None
            last_event = row.get("event") or "unknown"
            stale_after_s = 180 if exchange == "hyperliquid" else 75
            detail = row.get("detail") or last_event
            if last_event == "disconnected_or_error":
                state = "disconnected"
            elif last_event == "subscription_or_feed_error":
                state = "warning"
            elif status_age_s is None or status_age_s > stale_after_s:
                state = "disconnected"
                detail = (
                    f"No connection heartbeat for {status_age_s:.0f}s; "
                    "source data is unavailable until the stream reconnects."
                    if status_age_s is not None
                    else "No connection heartbeat has been recorded."
                )
            else:
                state = "connected"
            results.append({
                "exchange": exchange,
                "state": state,
                "detail": detail,
                "last_frame_ms": last_frame,
                "frame_age_seconds": round(age_s, 1) if age_s is not None else None,
                "status_age_seconds": round(status_age_s, 1) if status_age_s is not None else None,
                "stored_events": row.get("stored_events", 0),
            })
        return results
    except sqlite3.OperationalError:
        return [{"exchange": exchange, "state": "starting", "detail": "Database is initializing", "last_frame_ms": None, "stored_events": 0} for exchange in EXCHANGES]


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.collector_task = None
    app.state.discord_task = None
    if os.getenv("LIQ_AUTOSTART", "1").strip().lower() not in {"0", "false", "no"}:
        app.state.collector_task = asyncio.create_task(run_market_collector(DB_PATH), name="btc-liquidation-collector")

    discord_url = os.getenv("OPENLIQ_DISCORD_WEBHOOK_URL", "").strip()
    if discord_url and valid_webhook_url(discord_url):
        app.state.discord_task = asyncio.create_task(
            run_discord_webhook_worker(DB_PATH, discord_url),
            name="openliq-discord-webhook",
        )

    yield
    for task in (app.state.discord_task, app.state.collector_task):
        if task is not None:
            task.cancel()
    for task in (app.state.discord_task, app.state.collector_task):
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                pass


app = FastAPI(title="OPENLIQ BTC Liquidation Terminal", version="1.1.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/health")
async def api_health():
    health = connection_health()
    try:
        total = query_one(f"SELECT COUNT(*) AS n FROM liquidations WHERE {BTC_FILTER}") or {"n": 0}
        last = query_one("SELECT MAX(received_ts_ms) AS last_ms FROM raw_frames") or {"last_ms": None}
        symbols = query_one(f"SELECT COUNT(DISTINCT symbol) AS n FROM liquidations WHERE {BTC_FILTER}") or {"n": 0}
        legacy = query_one("SELECT COUNT(*) AS n FROM liquidations WHERE symbol <> 'BTCUSDT'") or {"n": 0}
    except sqlite3.OperationalError:
        total, last, symbols, legacy = {"n": 0}, {"last_ms": None}, {"n": 0}, {"n": 0}
    return {
        "status": "ok",
        "collector": "BTCUSDT-only perpetuals across Bybit, Binance USD-M, OKX and Hyperliquid index",
        "database": str(DB_PATH),
        "total_events": total["n"],
        "unique_symbols_seen": symbols["n"],
        "last_frame_ms": last["last_ms"],
        "legacy_non_btc_rows_hidden": legacy["n"],
        "hyperliquid_source": "Ironflow indexed BTC-PERP stream; keyless access is approximately 60 seconds delayed",
        "exchanges": health,
        "discord_webhook": (
            discord_delivery_health(DB_PATH, True)
            if valid_webhook_url(os.getenv("OPENLIQ_DISCORD_WEBHOOK_URL", "").strip())
            else {
                "enabled": False,
                "state": "invalid_configuration" if os.getenv("OPENLIQ_DISCORD_WEBHOOK_URL", "").strip() else "disabled",
            }
        ),
        "server_time_ms": int(time.time() * 1000),
    }


@app.get("/api/uptime")
async def api_uptime():
    """Public monitor endpoint: 200 only when all feeds and Discord delivery are healthy."""
    try:
        query_one("SELECT 1")
    except sqlite3.Error:
        return JSONResponse(
            status_code=503,
            content={"status": "unavailable", "keyword": "OPENLIQ_DATA_UNAVAILABLE", "reason": "SQLite database is not responding."},
        )

    exchange_status = connection_health()
    unavailable = [item for item in exchange_status if item.get("state") != "connected"]
    webhook_url = os.getenv("OPENLIQ_DISCORD_WEBHOOK_URL", "").strip()
    discord = (
        discord_delivery_health(DB_PATH, True)
        if valid_webhook_url(webhook_url)
        else {"enabled": False, "state": "disabled"}
    )
    if unavailable or not discord.get("enabled") or discord.get("state") != "enabled":
        return JSONResponse(
            status_code=503,
            content={
                "status": "degraded",
                "keyword": "OPENLIQ_DATA_UNAVAILABLE",
                "unavailable_sources": unavailable,
                "discord_webhook": discord,
            },
        )
    return {
        "status": "healthy",
        "keyword": "OPENLIQ_HEALTHY",
        "exchanges": exchange_status,
        "discord_webhook": discord,
    }


@app.get("/api/summary")
async def api_summary():
    now = int(time.time() * 1000)
    one_hour = now - 60 * 60 * 1000
    one_day = now - 24 * 60 * 60 * 1000
    try:
        total = query_one(f"SELECT COUNT(*) AS n FROM liquidations WHERE {BTC_FILTER}") or {"n": 0}
        last_hour = query_one(f"SELECT COUNT(*) AS n FROM liquidations WHERE {BTC_FILTER} AND event_ts_ms >= ?", (one_hour,)) or {"n": 0}
        last_day = query_one(f"SELECT COUNT(*) AS n FROM liquidations WHERE {BTC_FILTER} AND event_ts_ms >= ?", (one_day,)) or {"n": 0}
        by_exchange = query_rows(
            f"""
            SELECT exchange, COUNT(*) AS reports,
                   SUM(CASE WHEN liquidated_position_side='LONG' THEN 1 ELSE 0 END) AS long_reports,
                   SUM(CASE WHEN liquidated_position_side='SHORT' THEN 1 ELSE 0 END) AS short_reports,
                   MAX(received_ts_ms) AS last_received_ms
            FROM liquidations WHERE {BTC_FILTER} AND event_ts_ms >= ? GROUP BY exchange
            """, (one_hour,)
        )
        binance_rows = query_rows(
            "SELECT quote_currency, COALESCE(SUM(quote_notional),0) AS notional, COUNT(quote_notional) AS priced_reports FROM liquidations WHERE symbol='BTCUSDT' AND exchange='binance' AND event_ts_ms >= ? GROUP BY quote_currency",
            (one_day,),
        )
        hyperliquid_notional = query_one(
            "SELECT COALESCE(SUM(quote_notional),0) AS notional, COUNT(quote_notional) AS priced_reports FROM liquidations WHERE symbol='BTCUSDT' AND exchange='hyperliquid' AND event_ts_ms >= ?",
            (one_day,),
        ) or {"notional": 0, "priced_reports": 0}
    except sqlite3.OperationalError:
        total, last_hour, last_day = {"n": 0}, {"n": 0}, {"n": 0}
        by_exchange, binance_rows, hyperliquid_notional = [], [], {"notional": 0, "priced_reports": 0}
    exchange_map = {row["exchange"]: row for row in by_exchange}
    source_stats = []
    for name in EXCHANGES:
        row = exchange_map.get(name, {})
        source_stats.append({
            "exchange": name,
            "reports_1h": row.get("reports", 0),
            "long_reports_1h": row.get("long_reports", 0),
            "short_reports_1h": row.get("short_reports", 0),
            "last_received_ms": row.get("last_received_ms"),
        })
    return {
        "total_stored_reports": total["n"],
        "reported_events_1h": last_hour["n"],
        "reported_events_24h": last_day["n"],
        "source_stats_1h": source_stats,
        "binance_usdm_reported_notional_24h": {row["quote_currency"] or "UNKNOWN": row["notional"] for row in binance_rows},
        "binance_usdm_priced_reports_24h": sum(row["priced_reports"] for row in binance_rows),
        "hyperliquid_reported_usd_notional_24h": hyperliquid_notional["notional"],
        "hyperliquid_priced_reports_24h": hyperliquid_notional["priced_reports"],
        "exchange_health": connection_health(),
    }


@app.get("/api/events")
async def api_events(
    limit: int = Query(100, ge=1, le=500),
    symbol: str | None = None,
    exchange: str | None = None,
    side: str | None = None,
    after_id: int | None = Query(None, ge=0),
):
    clauses: list[str] = [BTC_FILTER]
    params: list[Any] = []
    if symbol and symbol.strip() and symbol.strip().upper() not in ("ALL", "*", "BTC", "BTCUSDT"):
        return {"events": []}
    if exchange and exchange.lower() in EXCHANGES:
        clauses.append("exchange = ?")
        params.append(exchange.lower())
    if side and side.upper() in ("LONG", "SHORT", "UNKNOWN"):
        clauses.append("liquidated_position_side = ?")
        params.append(side.upper())
    if after_id is not None:
        clauses.append("id > ?")
        params.append(after_id)
    where = "WHERE " + " AND ".join(clauses)
    params.append(limit)
    try:
        rows = query_rows(
            f"""
            SELECT id, exchange, symbol, native_symbol, market_type, event_ts_ms, received_ts_ms,
                   liquidated_position_side, order_side, size_raw, size_value, size_unit,
                   bankruptcy_price, liquidation_mark_price, avg_execution_price,
                   quote_notional, quote_currency, classification_method
            FROM liquidations {where}
            ORDER BY event_ts_ms DESC, id DESC LIMIT ?
            """, tuple(params)
        )
    except sqlite3.OperationalError:
        rows = []
    return {"events": rows}


@app.get("/api/export.csv")
def api_export_csv(symbol: str | None = None, exchange: str | None = None, side: str | None = None):
    clauses: list[str] = [BTC_FILTER]
    params: list[Any] = []
    if symbol and symbol.strip() and symbol.strip().upper() not in ("ALL", "*", "BTC", "BTCUSDT"):
        clauses.append("1=0")
    if exchange and exchange.lower() in EXCHANGES:
        clauses.append("exchange = ?")
        params.append(exchange.lower())
    if side and side.upper() in ("LONG", "SHORT", "UNKNOWN"):
        clauses.append("liquidated_position_side = ?")
        params.append(side.upper())
    where = "WHERE " + " AND ".join(clauses)
    headers = [
        "id", "exchange", "symbol", "native_symbol", "market_type", "event_ts_ms", "received_ts_ms",
        "liquidated_position_side", "order_side", "size_raw", "size_value", "size_unit",
        "bankruptcy_price", "liquidation_mark_price", "avg_execution_price", "quote_notional",
        "quote_currency", "classification_method", "event_json",
    ]

    def rows_as_csv():
        db = db_connect()
        try:
            out = io.StringIO()
            writer = csv.writer(out)
            writer.writerow(headers)
            yield out.getvalue()
            out.seek(0)
            out.truncate(0)
            cursor = db.execute(
                f"""
                SELECT id, exchange, symbol, native_symbol, market_type, event_ts_ms, received_ts_ms,
                       liquidated_position_side, order_side, size_raw, size_value, size_unit,
                       bankruptcy_price, liquidation_mark_price, avg_execution_price, quote_notional,
                       quote_currency, classification_method, event_json
                FROM liquidations {where} ORDER BY event_ts_ms DESC, id DESC
                """, tuple(params)
            )
            for row in cursor:
                writer.writerow([row[key] for key in headers])
                yield out.getvalue()
                out.seek(0)
                out.truncate(0)
        finally:
            db.close()

    return StreamingResponse(
        rows_as_csv(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="openliq_btc_liquidations.csv"'},
    )


@app.get("/api/activity")
async def api_activity(minutes: int = Query(60, ge=5, le=240)):
    start = int(time.time() * 1000) - minutes * 60_000
    try:
        rows = query_rows(
            f"""
            SELECT (event_ts_ms / 60000) * 60000 AS minute_ms, exchange,
                   COUNT(*) AS reports,
                   SUM(CASE WHEN liquidated_position_side='LONG' THEN 1 ELSE 0 END) AS long_reports,
                   SUM(CASE WHEN liquidated_position_side='SHORT' THEN 1 ELSE 0 END) AS short_reports
            FROM liquidations WHERE {BTC_FILTER} AND event_ts_ms >= ?
            GROUP BY minute_ms, exchange ORDER BY minute_ms
            """, (start,)
        )
    except sqlite3.OperationalError:
        rows = []
    return {"minutes": minutes, "series": rows}


@app.get("/api/symbols")
async def api_symbols():
    try:
        count = query_one(f"SELECT COUNT(*) AS n FROM liquidations WHERE {BTC_FILTER}") or {"n": 0}
    except sqlite3.OperationalError:
        count = {"n": 0}
    return {"symbols": ["BTCUSDT"] if count["n"] else []}


@app.websocket("/ws/live")
async def websocket_live(websocket: WebSocket):
    await websocket.accept()
    try:
        latest = query_one(f"SELECT COALESCE(MAX(id),0) AS id FROM liquidations WHERE {BTC_FILTER}") or {"id": 0}
        last_id = int(latest["id"] or 0)
    except sqlite3.OperationalError:
        last_id = 0
    last_status = 0.0
    try:
        while True:
            try:
                await asyncio.wait_for(websocket.receive_text(), timeout=0.6)
            except asyncio.TimeoutError:
                pass
            except WebSocketDisconnect:
                return
            try:
                rows = query_rows(
                    f"""
                    SELECT id, exchange, symbol, native_symbol, market_type, event_ts_ms, received_ts_ms,
                           liquidated_position_side, order_side, size_raw, size_value, size_unit,
                           bankruptcy_price, liquidation_mark_price, avg_execution_price,
                           quote_notional, quote_currency, classification_method
                    FROM liquidations WHERE {BTC_FILTER} AND id > ? ORDER BY id LIMIT 200
                    """, (last_id,)
                )
            except sqlite3.OperationalError:
                rows = []
            for row in rows:
                await websocket.send_json({"type": "event", "data": row})
                last_id = max(last_id, int(row["id"]))
            now = time.monotonic()
            if now - last_status >= 5:
                await websocket.send_json({"type": "health", "data": connection_health()})
                last_status = now
            await asyncio.sleep(0.05)
    except WebSocketDisconnect:
        return
    except Exception:
        try:
            await websocket.close()
        except Exception:
            pass
