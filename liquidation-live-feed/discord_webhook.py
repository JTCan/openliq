"""Optional, persistent Discord incoming-webhook relay for OPENLIQ BTC reports.

This worker is started by the single FastAPI process only when
OPENLIQ_DISCORD_WEBHOOK_URL is configured. It reads the existing SQLite tape;
it never starts a second exchange collector.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp

LOG = logging.getLogger("discord_webhook")
BATCH_SIZE = 10  # Discord accepts up to 10 embeds in a webhook message.
POLL_SECONDS = 1.0
RETRY_SECONDS = 5.0
STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS discord_delivery_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_event_id INTEGER NOT NULL,
    last_attempt_ts_ms INTEGER,
    last_success_ts_ms INTEGER,
    last_error TEXT
);
"""
EVENT_COLUMNS = """
id, exchange, symbol, market_type, event_ts_ms, received_ts_ms,
liquidated_position_side, size_raw, size_unit, bankruptcy_price,
liquidation_mark_price, avg_execution_price, quote_notional, quote_currency
"""


WORKER_HEALTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS discord_worker_health (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_heartbeat_ts_ms INTEGER NOT NULL
);
"""
WORKER_HEARTBEAT_INTERVAL_SECONDS = 30
WORKER_STALE_AFTER_SECONDS = 90


def valid_webhook_url(url: str) -> bool:
    """Accept Discord webhook URLs only; this also prevents arbitrary-URL posting."""
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return False
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    return (
        parsed.scheme == "https"
        and parsed.hostname in {"discord.com", "discordapp.com"}
        and len(parts) == 4
        and parts[0] == "api"
        and parts[1] == "webhooks"
        and bool(parts[2])
        and bool(parts[3])
    )


def db_connect(database: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(database, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=5000")
    return connection


def ensure_delivery_state(database: Path) -> bool:
    """Create a cursor at the current tape end on first enable; avoid history spam."""
    database.parent.mkdir(parents=True, exist_ok=True)
    db = db_connect(database)
    try:
        db.execute(STATE_SCHEMA)
        current = db.execute("SELECT last_event_id FROM discord_delivery_state WHERE id=1").fetchone()
        if current is not None:
            return True
        try:
            row = db.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM liquidations").fetchone()
        except sqlite3.OperationalError:
            db.rollback()
            return False
        db.execute(
            "INSERT INTO discord_delivery_state(id,last_event_id) VALUES(1,?)",
            (int(row["max_id"] or 0),),
        )
        db.commit()
        return True
    finally:
        db.close()


def load_delivery_state(database: Path) -> dict[str, Any] | None:
    db = db_connect(database)
    try:
        db.execute(STATE_SCHEMA)
        row = db.execute(
            "SELECT last_event_id,last_attempt_ts_ms,last_success_ts_ms,last_error "
            "FROM discord_delivery_state WHERE id=1"
        ).fetchone()
        db.commit()
        return dict(row) if row else None
    finally:
        db.close()


def pending_events(database: Path, after_id: int, limit: int = BATCH_SIZE) -> list[dict[str, Any]]:
    db = db_connect(database)
    try:
        rows = db.execute(
            f"SELECT {EVENT_COLUMNS} FROM liquidations "
            "WHERE symbol='BTCUSDT' AND id>? ORDER BY id LIMIT ?",
            (after_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        db.close()


def touch_worker_heartbeat(database: Path) -> None:
    db = db_connect(database)
    try:
        db.execute(WORKER_HEALTH_SCHEMA)
        db.execute(
            """
            INSERT INTO discord_worker_health(id,last_heartbeat_ts_ms) VALUES(1,?)
            ON CONFLICT(id) DO UPDATE SET last_heartbeat_ts_ms=excluded.last_heartbeat_ts_ms
            """,
            (int(time.time() * 1000),),
        )
        db.commit()
    finally:
        db.close()


def record_alert_success(database: Path) -> None:
    """Clear a previous delivery error after a status alert was successfully posted."""
    db = db_connect(database)
    try:
        db.execute(STATE_SCHEMA)
        db.execute(
            "UPDATE discord_delivery_state SET last_error=NULL WHERE id=1"
        )
        db.commit()
    finally:
        db.close()


def record_attempt(database: Path) -> None:
    db = db_connect(database)
    try:
        db.execute(STATE_SCHEMA)
        db.execute(
            "UPDATE discord_delivery_state SET last_attempt_ts_ms=? WHERE id=1",
            (int(time.time() * 1000),),
        )
        db.commit()
    finally:
        db.close()


def record_failure(database: Path, message: str) -> None:
    db = db_connect(database)
    try:
        db.execute(STATE_SCHEMA)
        db.execute(
            "UPDATE discord_delivery_state SET last_error=? WHERE id=1",
            (message[:240],),
        )
        db.commit()
    finally:
        db.close()


def record_success(database: Path, last_event_id: int) -> None:
    db = db_connect(database)
    try:
        db.execute(STATE_SCHEMA)
        db.execute(
            "UPDATE discord_delivery_state "
            "SET last_event_id=?, last_success_ts_ms=?, last_error=NULL WHERE id=1",
            (last_event_id, int(time.time() * 1000)),
        )
        db.commit()
    finally:
        db.close()


def _fmt_number(value: Any, decimals: int = 2) -> str:
    try:
        return f"{float(value):,.{decimals}f}"
    except (TypeError, ValueError, OverflowError):
        return str(value)


def event_embed(event: dict[str, Any]) -> dict[str, Any]:
    """Build a source-faithful embed; preserve each exchange's own price semantics."""
    side = str(event.get("liquidated_position_side") or "UNKNOWN").upper()
    exchange = str(event.get("exchange") or "unknown").upper()
    title_side = {"LONG": "LONG", "SHORT": "SHORT"}.get(side, "UNKNOWN-SIDE")
    fields = [
        {"name": "Report ID", "value": f"`{int(event['id'])}`", "inline": True},
        {"name": "Reported size", "value": f"`{event.get('size_raw') or 'n/a'}`\n{event.get('size_unit') or 'unit not supplied'}", "inline": True},
    ]

    price_specs = (
        ("bankruptcy_price", "Bankruptcy price"),
        ("liquidation_mark_price", "Liquidation mark price"),
        ("avg_execution_price", "Average execution price"),
    )
    for key, label in price_specs:
        value = event.get(key)
        if value is not None:
            fields.append({"name": label, "value": f"`{_fmt_number(value, 2)}`", "inline": True})

    notional = event.get("quote_notional")
    if notional is not None:
        currency = str(event.get("quote_currency") or "quote units")
        fields.append({
            "name": "Reported notional",
            "value": f"`{_fmt_number(notional, 2)} {currency}`",
            "inline": True,
        })

    timestamp_ms = event.get("event_ts_ms") or event.get("received_ts_ms")
    embed: dict[str, Any] = {
        "title": f"{title_side} liquidation report · {exchange}",
        "description": f"**BTCUSDT** · {event.get('market_type') or 'perpetual'}",
        "color": 0xE74C3C if side == "LONG" else (0x2ECC71 if side == "SHORT" else 0x95A5A6),
        "fields": fields,
        "footer": {"text": "OPENLIQ · Reported venue data, not a complete liquidation census"},
    }
    if timestamp_ms:
        embed["timestamp"] = datetime.fromtimestamp(int(timestamp_ms) / 1000, tz=timezone.utc).isoformat()
    if str(event.get("exchange")) == "hyperliquid":
        embed["footer"]["text"] = "OPENLIQ · Hyperliquid via Ironflow index · approx. 60s delay · fill-level rows"
    return embed


def batch_payload(events: list[dict[str, Any]]) -> dict[str, Any]:
    batch = events[:BATCH_SIZE]
    count = len(batch)
    label = "report" if count == 1 else "reports"
    return {
        "username": "OPENLIQ",
        "content": f"**{count} new BTC liquidation {label}**",
        "embeds": [event_embed(event) for event in batch],
        "allowed_mentions": {"parse": []},
    }


SOURCE_EXCHANGES = ("bybit", "binance", "okx", "hyperliquid")
SOURCE_HEARTBEAT_LIMIT_SECONDS = {
    "bybit": 75,
    "binance": 75,
    "okx": 75,
    "hyperliquid": 180,
}
SOURCE_ALERT_SCHEMA = """
CREATE TABLE IF NOT EXISTS discord_source_alert_state (
    exchange TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    updated_ts_ms INTEGER NOT NULL
);
"""


def source_health_snapshot(database: Path, now_ms: int | None = None) -> dict[str, dict[str, Any]]:
    """Evaluate transport/session status, not liquidation-event frequency."""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    snapshot = {
        name: {
            "state": "starting",
            "detail": "Waiting for the source connection status.",
            "status_age_seconds": None,
        }
        for name in SOURCE_EXCHANGES
    }
    db = db_connect(database)
    try:
        try:
            rows = db.execute(
                """
                SELECT e.exchange, e.event, e.timestamp_ms, e.detail
                FROM connection_events e
                WHERE e.id = (
                    SELECT MAX(e2.id) FROM connection_events e2
                    WHERE e2.exchange=e.exchange
                )
                """
            ).fetchall()
        except sqlite3.OperationalError:
            return snapshot
        for row in rows:
            exchange = str(row["exchange"])
            if exchange not in snapshot:
                continue
            age_s = max(0.0, (now - int(row["timestamp_ms"])) / 1000)
            event = str(row["event"] or "")
            if event in {"disconnected_or_error", "subscription_or_feed_error"}:
                state = "unavailable"
                detail = str(row["detail"] or event)
            elif age_s > SOURCE_HEARTBEAT_LIMIT_SECONDS[exchange]:
                state = "unavailable"
                detail = (
                    f"No connection heartbeat for {age_s:.0f} seconds; "
                    "the source session may be stalled or disconnected."
                )
            else:
                state = "connected"
                detail = str(row["detail"] or event or "Connection healthy")
            snapshot[exchange] = {
                "state": state,
                "detail": detail,
                "status_age_seconds": round(age_s, 1),
            }
        return snapshot
    finally:
        db.close()


def all_source_connections_healthy(snapshot: dict[str, dict[str, Any]]) -> bool:
    """Require every configured feed to have a fresh healthy connection."""
    return bool(SOURCE_EXCHANGES) and all(
        snapshot.get(exchange, {}).get("state") == "connected"
        for exchange in SOURCE_EXCHANGES
    )


def prepare_source_status_alerts(
    database: Path, now_ms: int | None = None
) -> tuple[dict[str, str], str | None]:
    """Return status changes that need a Discord alert and a durable state update."""
    snapshot = source_health_snapshot(database, now_ms)
    db = db_connect(database)
    try:
        db.execute(SOURCE_ALERT_SCHEMA)
        saved_rows = db.execute(
            "SELECT exchange,state FROM discord_source_alert_state"
        ).fetchall()
        previous = {row["exchange"]: row["state"] for row in saved_rows}
        changes: dict[str, str] = {}
        alerts: list[str] = []
        connected = [name for name, item in snapshot.items() if item["state"] == "connected"]
        unavailable = [name for name, item in snapshot.items() if item["state"] == "unavailable"]
        not_healthy = [name for name, item in snapshot.items() if item["state"] != "connected"]

        for exchange in SOURCE_EXCHANGES:
            current = snapshot[exchange]["state"]
            prior = previous.get(exchange)
            if prior is None:
                changes[exchange] = current
                if current == "unavailable":
                    alerts.append(
                        f"DATA UNAVAILABLE — {exchange.upper()}\n{snapshot[exchange]['detail']}"
                    )
            elif current != prior:
                changes[exchange] = current
                if current == "unavailable":
                    alerts.append(
                        f"DATA UNAVAILABLE — {exchange.upper()}\n{snapshot[exchange]['detail']}"
                    )
                elif current == "connected" and prior == "unavailable":
                    alerts.append(
                        f"DATA RESTORED — {exchange.upper()} connection is healthy again."
                    )

        message = None
        if alerts:
            if not_healthy:
                if unavailable and not connected and len(unavailable) == len(SOURCE_EXCHANGES):
                    heading = "🚨 **OPENLIQ: ALL SOURCE DATA UNAVAILABLE**"
                else:
                    heading = "⚠️ **OPENLIQ: DATA UNAVAILABLE — PUBLISHING PAUSED**"
                unavailable_names = ", ".join(name.upper() for name in not_healthy)
                healthy_names = ", ".join(name.upper() for name in connected) or "none confirmed"
                footer = (
                    f"Not healthy: {unavailable_names}. Healthy: {healthy_names}. "
                    "All liquidation-report posting is paused until all four source connections "
                    "are healthy. Reports already captured from working sources are held in "
                    "SQLite and will be forwarded after recovery with their original timestamps."
                )
            else:
                heading = "✅ **OPENLIQ: ALL SOURCE CONNECTIONS RESTORED**"
                footer = (
                    "All four source connections are healthy again. Queued liquidation-report "
                    "delivery has resumed."
                )
            message = heading + "\n\n" + "\n\n".join(alerts) + "\n\n" + footer

        if not changes:
            db.commit()
        return changes, message
    finally:
        db.close()


def save_source_alert_states(database: Path, changes: dict[str, str]) -> None:
    if not changes:
        return
    db = db_connect(database)
    try:
        db.execute(SOURCE_ALERT_SCHEMA)
        stamp = int(time.time() * 1000)
        db.executemany(
            """
            INSERT INTO discord_source_alert_state(exchange,state,updated_ts_ms)
            VALUES(?,?,?)
            ON CONFLICT(exchange) DO UPDATE SET
                state=excluded.state, updated_ts_ms=excluded.updated_ts_ms
            """,
            [(exchange, state, stamp) for exchange, state in changes.items()],
        )
        db.commit()
    finally:
        db.close()


async def send_source_status_alert(
    session: aiohttp.ClientSession,
    url: str,
    message: str,
) -> tuple[str, float, str | None]:
    return await post_payload(
        session,
        url,
        {
            "username": "OPENLIQ",
            "content": message,
            "allowed_mentions": {"parse": []},
        },
    )


def discord_delivery_health(database: Path, enabled: bool) -> dict[str, Any]:
    if not enabled:
        return {"enabled": False, "state": "disabled"}
    try:
        state = load_delivery_state(database)
        db = db_connect(database)
        try:
            table = db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='discord_worker_health'"
            ).fetchone()
            worker = (
                db.execute("SELECT last_heartbeat_ts_ms FROM discord_worker_health WHERE id=1").fetchone()
                if table else None
            )
        finally:
            db.close()
    except sqlite3.Error:
        state, worker = None, None
    if state is None:
        return {"enabled": True, "state": "starting"}
    if worker is None:
        return {
            "enabled": True,
            "state": "warning" if state.get("last_error") else "starting",
            "last_error": state.get("last_error"),
        }
    now = int(time.time() * 1000)
    heartbeat_ms = int(worker["last_heartbeat_ts_ms"])
    heartbeat_age_s = max(0.0, (now - heartbeat_ms) / 1000)
    if state.get("last_error") or heartbeat_age_s > WORKER_STALE_AFTER_SECONDS:
        delivery_state = "warning"
    else:
        delivery_state = "enabled"
    return {
        "enabled": True,
        "state": delivery_state,
        "worker_heartbeat_age_seconds": round(heartbeat_age_s, 1),
        "last_delivered_event_id": state.get("last_event_id"),
        "last_attempt_ts_ms": state.get("last_attempt_ts_ms"),
        "last_success_ts_ms": state.get("last_success_ts_ms"),
        "last_error": state.get("last_error") or (
            "Discord sender heartbeat is stale." if delivery_state == "warning" else None
        ),
    }


def _retry_after(response: aiohttp.ClientResponse, body: str) -> float:
    try:
        value = response.headers.get("Retry-After")
        if value is not None:
            return max(1.0, min(60.0, float(value)))
    except (TypeError, ValueError):
        pass
    try:
        import json
        payload = json.loads(body)
        return max(1.0, min(60.0, float(payload.get("retry_after", RETRY_SECONDS))))
    except (ValueError, TypeError, AttributeError):
        return RETRY_SECONDS


async def post_payload(session: aiohttp.ClientSession, url: str, payload: dict[str, Any]) -> tuple[str, float, str | None]:
    """Return (result, retry_delay, safe_error); result is sent/retry/stop."""
    try:
        async with session.post(url, json=payload, params={"wait": "true"}) as response:
            body = await response.text()
            if 200 <= response.status < 300:
                return "sent", 0.0, None
            if response.status == 429:
                return "retry", _retry_after(response, body), "Discord rate limit (429)"
            if 500 <= response.status < 600 or response.status in {408, 425}:
                return "retry", RETRY_SECONDS, f"Discord temporary HTTP {response.status}"
            # A bad webhook URL/permission is not retried: repeated 404s can trigger restrictions.
            return "stop", 0.0, f"Discord rejected webhook with HTTP {response.status}"
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        return "retry", RETRY_SECONDS, f"Webhook network error: {type(exc).__name__}"


async def send_test_message(url: str) -> bool:
    if not valid_webhook_url(url):
        raise ValueError("OPENLIQ_DISCORD_WEBHOOK_URL must be a Discord HTTPS webhook URL.")
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        result, _, error = await post_payload(
            session, url,
            {
                "username": "OPENLIQ",
                "content": "OPENLIQ Discord webhook test succeeded. New BTC liquidation reports will appear here.",
                "allowed_mentions": {"parse": []},
            },
        )
    if result != "sent":
        raise RuntimeError(error or "Discord webhook test failed.")
    return True


async def run_discord_webhook_worker(database: Path, webhook_url: str) -> None:
    """Forward newly stored BTC rows, persisting the delivery cursor across restarts."""
    if not valid_webhook_url(webhook_url):
        LOG.error("Discord webhook disabled: configured URL is not a valid Discord HTTPS webhook endpoint")
        return

    timeout = aiohttp.ClientTimeout(total=15, connect=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        last_worker_heartbeat = 0.0
        while True:
            try:
                if not ensure_delivery_state(database):
                    await asyncio.sleep(POLL_SECONDS)
                    continue
                monotonic_now = time.monotonic()
                if monotonic_now - last_worker_heartbeat >= WORKER_HEARTBEAT_INTERVAL_SECONDS:
                    touch_worker_heartbeat(database)
                    last_worker_heartbeat = monotonic_now

                # Report source-health transitions independently of liquidation activity.
                # A quiet market is not a failed feed; this uses collector session heartbeats.
                changes, health_message = prepare_source_status_alerts(database)
                if health_message:
                    result, retry_delay, error = await send_source_status_alert(
                        session, webhook_url, health_message
                    )
                    if result == "sent":
                        save_source_alert_states(database, changes)
                        record_alert_success(database)
                        LOG.warning("Delivered OPENLIQ source-health alert to Discord")
                    else:
                        record_failure(database, error or "Discord source-health alert failed")
                        if result == "stop":
                            LOG.error("%s; Discord relay stopped. Check webhook configuration and restart OPENLIQ.", error)
                            return
                        await asyncio.sleep(retry_delay)
                        continue
                else:
                    save_source_alert_states(database, changes)

                # Strict cross-exchange integrity mode: do not publish a partial feed.
                # Hold the queued rows until every source has a fresh healthy heartbeat.
                current_sources = source_health_snapshot(database)
                if not all_source_connections_healthy(current_sources):
                    await asyncio.sleep(POLL_SECONDS)
                    continue

                state = load_delivery_state(database) or {"last_event_id": 0}
                cursor = int(state.get("last_event_id") or 0)
                events = pending_events(database, cursor, BATCH_SIZE)
                if not events:
                    await asyncio.sleep(POLL_SECONDS)
                    continue

                record_attempt(database)
                result, retry_delay, error = await post_payload(session, webhook_url, batch_payload(events))
                if result == "sent":
                    record_success(database, int(events[-1]["id"]))
                    LOG.info("Delivered %s OPENLIQ BTC report(s) to Discord (through event id %s)", len(events), events[-1]["id"])
                    continue
                record_failure(database, error or "Unknown Discord webhook error")
                if result == "stop":
                    LOG.error("%s; Discord relay stopped. Check the webhook URL/permissions, then restart OPENLIQ.", error)
                    return
                LOG.warning("%s; retrying Discord delivery.", error)
                await asyncio.sleep(retry_delay)
            except asyncio.CancelledError:
                raise
            except (sqlite3.Error, OSError) as exc:
                LOG.warning("Discord relay local database error: %s", type(exc).__name__)
                await asyncio.sleep(RETRY_SECONDS)


async def _main() -> None:
    parser = argparse.ArgumentParser(description="Test the configured OPENLIQ Discord webhook.")
    parser.add_argument("--test", action="store_true", help="send one test message and exit")
    args = parser.parse_args()
    if not args.test:
        parser.error("use --test to send a webhook verification message")
    url = os.getenv("OPENLIQ_DISCORD_WEBHOOK_URL", "").strip()
    await send_test_message(url)
    print("Discord webhook test sent successfully.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(_main())
