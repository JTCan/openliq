"""Lightweight OPENLIQ runtime for very small always-on container hosts.

Runs the existing BTC collectors and Discord sender in one process, with a tiny
HTTP health server for an independent uptime monitor. It intentionally omits the
full visual dashboard and FastAPI stack to reduce memory use.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from aiohttp import web

from discord_webhook import (
    discord_delivery_health,
    run_discord_webhook_worker,
    source_health_snapshot,
    valid_webhook_url,
)
from market_collector import run_market_collector

LOG = logging.getLogger("openliq_hosted")
DB_PATH = Path(
    os.getenv("LIQ_DB_PATH", "/data/liquidations.sqlite3")
).expanduser().resolve()
DEFAULT_RETENTION_DAYS = 14
DEFAULT_DB_WARN_BYTES = 200 * 1024 * 1024


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone() is not None


def prune_old_records(
    database: Path,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    now_ms: int | None = None,
) -> dict[str, int]:
    """Trim only old rows already delivered to Discord; keep undelivered events."""
    if retention_days < 1:
        raise ValueError("retention_days must be at least 1")
    if not database.exists():
        return {"liquidations": 0, "raw_frames": 0, "connection_events": 0}

    cutoff = int(now_ms if now_ms is not None else time.time() * 1000) - retention_days * 86_400_000
    db = sqlite3.connect(database, timeout=5)
    counts = {"liquidations": 0, "raw_frames": 0, "connection_events": 0}
    try:
        db.execute("PRAGMA busy_timeout=5000")
        if _table_exists(db, "discord_delivery_state"):
            row = db.execute(
                "SELECT last_event_id FROM discord_delivery_state WHERE id=1"
            ).fetchone()
            delivered_id = int(row[0]) if row else 0
        else:
            delivered_id = 0

        if _table_exists(db, "liquidations"):
            cursor = db.execute(
                """
                DELETE FROM liquidations
                WHERE COALESCE(event_ts_ms, received_ts_ms) < ?
                  AND id <= ?
                """,
                (cutoff, delivered_id),
            )
            counts["liquidations"] = max(0, cursor.rowcount)

        if _table_exists(db, "raw_frames"):
            cursor = db.execute(
                """
                DELETE FROM raw_frames
                WHERE received_ts_ms < ?
                  AND NOT EXISTS (
                      SELECT 1 FROM liquidations
                      WHERE liquidations.raw_frame_id = raw_frames.id
                  )
                """,
                (cutoff,),
            )
            counts["raw_frames"] = max(0, cursor.rowcount)

        if _table_exists(db, "connection_events"):
            cursor = db.execute(
                "DELETE FROM connection_events WHERE timestamp_ms < ?",
                (cutoff,),
            )
            counts["connection_events"] = max(0, cursor.rowcount)

        db.commit()
        return counts
    finally:
        db.close()


async def maintenance_loop(database: Path, retention_days: int) -> None:
    """Run bounded database retention without blocking the async collector."""
    while True:
        await asyncio.sleep(6 * 60 * 60)
        try:
            result = await asyncio.to_thread(
                prune_old_records, database, retention_days
            )
            if any(result.values()):
                LOG.info("Applied database retention: %s", result)
        except asyncio.CancelledError:
            raise
        except (sqlite3.Error, OSError, ValueError) as exc:
            LOG.warning("Database retention pass failed: %s", type(exc).__name__)


def health_report(
    database: Path = DB_PATH,
    webhook_url: str | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Build the detailed health status used by /api/health and /api/uptime."""
    url = (webhook_url if webhook_url is not None else os.getenv(
        "OPENLIQ_DISCORD_WEBHOOK_URL", ""
    )).strip()
    db_error: str | None = None
    db_ok = False
    db_size = 0
    try:
        database.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(database, timeout=2)
        try:
            check = db.execute("PRAGMA quick_check").fetchone()
            db_ok = bool(check and check[0] == "ok")
            if not db_ok:
                db_error = "SQLite quick_check did not return ok."
        finally:
            db.close()
        for candidate in (
            database,
            Path(str(database) + "-wal"),
            Path(str(database) + "-shm"),
        ):
            if candidate.exists():
                db_size += candidate.stat().st_size
    except (sqlite3.Error, OSError) as exc:
        db_error = f"SQLite unavailable: {type(exc).__name__}"

    sources = source_health_snapshot(database, now_ms)
    discord = (
        discord_delivery_health(database, True)
        if valid_webhook_url(url)
        else {
            "enabled": False,
            "state": "invalid_configuration" if url else "disabled",
        }
    )

    unavailable = [
        {"exchange": name, **status}
        for name, status in sources.items()
        if status.get("state") != "connected"
    ]
    try:
        max_db_bytes = max(
            16 * 1024 * 1024,
            int(os.getenv("LIQ_DB_WARN_BYTES", str(DEFAULT_DB_WARN_BYTES))),
        )
    except ValueError:
        max_db_bytes = DEFAULT_DB_WARN_BYTES

    issues: list[str] = []
    if not db_ok:
        issues.append(db_error or "Database integrity check failed.")
    if unavailable:
        issues.append("One or more exchange data connections are unavailable.")
    if not discord.get("enabled") or discord.get("state") != "enabled":
        issues.append("Discord delivery worker is not healthy.")
    if db_size >= max_db_bytes:
        issues.append(
            f"SQLite database reached its configured warning limit "
            f"({db_size} bytes of {max_db_bytes} bytes)."
        )

    healthy = not issues
    return {
        "status": "healthy" if healthy else "degraded",
        "keyword": "OPENLIQ_HEALTHY" if healthy else "OPENLIQ_DATA_UNAVAILABLE",
        "database": {
            "state": "ok" if db_ok else "unavailable",
            "size_bytes": db_size,
            "warning_limit_bytes": max_db_bytes,
            "error": db_error,
        },
        "exchanges": sources,
        "unavailable_sources": unavailable,
        "discord_webhook": discord,
        "issues": issues,
        "server_time_ms": int(now_ms if now_ms is not None else time.time() * 1000),
    }


async def live_handler(_request: web.Request) -> web.Response:
    """Liveness only: 200 while the HTTP process is able to answer."""
    return web.Response(text="OPENLIQ process is running.\n", content_type="text/plain")


async def health_handler(request: web.Request) -> web.Response:
    report = await asyncio.to_thread(
        health_report,
        request.app["database"],
        os.getenv("OPENLIQ_DISCORD_WEBHOOK_URL", ""),
    )
    status_code = 200 if report["status"] == "healthy" else 503
    return web.json_response(report, status=status_code)


async def uptime_handler(request: web.Request) -> web.Response:
    """Strict monitor endpoint: 503 for partial sources or a failed Discord relay."""
    return await health_handler(request)


async def root_handler(_request: web.Request) -> web.Response:
    return web.Response(
        text=(
            "OPENLIQ BTC data relay is running. "
            "Health: /api/health | Monitor: /api/uptime\n"
        ),
        content_type="text/plain",
    )


async def on_startup(app: web.Application) -> None:
    database: Path = app["database"]
    database.parent.mkdir(parents=True, exist_ok=True)

    app["collector_task"] = asyncio.create_task(
        run_market_collector(database),
        name="btc-liquidation-collector",
    )

    webhook_url = os.getenv("OPENLIQ_DISCORD_WEBHOOK_URL", "").strip()
    app["discord_task"] = None
    if valid_webhook_url(webhook_url):
        app["discord_task"] = asyncio.create_task(
            run_discord_webhook_worker(database, webhook_url),
            name="openliq-discord-webhook",
        )
    else:
        LOG.error(
            "Discord relay is disabled: set OPENLIQ_DISCORD_WEBHOOK_URL "
            "in the host's secret environment settings."
        )

    try:
        retention_days = max(1, int(os.getenv("LIQ_RETENTION_DAYS", "14")))
    except ValueError:
        retention_days = DEFAULT_RETENTION_DAYS
    app["maintenance_task"] = asyncio.create_task(
        maintenance_loop(database, retention_days),
        name="openliq-database-retention",
    )


async def on_cleanup(app: web.Application) -> None:
    tasks = [
        app.get("maintenance_task"),
        app.get("discord_task"),
        app.get("collector_task"),
    ]
    tasks = [task for task in tasks if task is not None]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def create_app(database: Path | None = None) -> web.Application:
    app = web.Application()
    app["database"] = Path(database or DB_PATH)
    app.router.add_get("/", root_handler)
    app.router.add_get("/live", live_handler)
    app.router.add_get("/api/health", health_handler)
    app.router.add_get("/api/uptime", uptime_handler)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        port = int(os.getenv("PORT", "3000"))
    except ValueError as exc:
        raise SystemExit("PORT must be an integer") from exc
    if not 1 <= port <= 65535:
        raise SystemExit("PORT must be between 1 and 65535")
    LOG.info("Starting lightweight OPENLIQ BTC relay")
    web.run_app(create_app(), host="0.0.0.0", port=port, print=None)


if __name__ == "__main__":
    main()
