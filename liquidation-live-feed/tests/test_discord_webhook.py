import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from discord_webhook import (
    batch_payload,
    discord_delivery_health,
    ensure_delivery_state,
    event_embed,
    load_delivery_state,
    pending_events,
    record_failure,
    record_success,
    all_source_connections_healthy,
    prepare_source_status_alerts,
    save_source_alert_states,
    source_health_snapshot,
    touch_worker_heartbeat,
    valid_webhook_url,
)


class DiscordWebhookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "openliq.sqlite3"
        db = sqlite3.connect(self.db_path)
        db.execute(
            """CREATE TABLE liquidations (
                id INTEGER PRIMARY KEY,
                exchange TEXT, symbol TEXT, market_type TEXT,
                event_ts_ms INTEGER, received_ts_ms INTEGER,
                liquidated_position_side TEXT, size_raw TEXT, size_unit TEXT,
                bankruptcy_price REAL, liquidation_mark_price REAL,
                avg_execution_price REAL, quote_notional REAL, quote_currency TEXT
            )"""
        )
        db.execute(
            """INSERT INTO liquidations VALUES
            (1,'bybit','BTCUSDT','linear_perpetual',1800000000000,1800000000001,
             'LONG','0.25','exchange_reported_size_unit',90000,NULL,NULL,NULL,NULL),
            (2,'hyperliquid','BTCUSDT','linear_perpetual',1800000000100,1800000000101,
             'SHORT','0.5','BTC',NULL,NULL,89900,44950,'USD'),
            (3,'bybit','ETHUSDT','linear_perpetual',1800000000200,1800000000201,
             'SHORT','1','reported',2500,NULL,NULL,NULL,NULL)"""
        )
        db.execute(
            """CREATE TABLE connection_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp_ms INTEGER NOT NULL,
                exchange TEXT NOT NULL,
                event TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                detail TEXT
            )"""
        )
        db.commit()
        db.close()

    def tearDown(self):
        self.temp.cleanup()

    def test_accepts_only_discord_https_webhook_urls(self):
        self.assertTrue(valid_webhook_url("https://discord.com/api/webhooks/123/secret"))
        self.assertTrue(valid_webhook_url("https://discordapp.com/api/webhooks/123/secret"))
        self.assertFalse(valid_webhook_url("http://discord.com/api/webhooks/123/secret"))
        self.assertFalse(valid_webhook_url("https://example.com/api/webhooks/123/secret"))
        self.assertFalse(valid_webhook_url("https://discord.com/channels/123"))

    def test_initial_cursor_skips_existing_history(self):
        self.assertTrue(ensure_delivery_state(self.db_path))
        state = load_delivery_state(self.db_path)
        self.assertEqual(state["last_event_id"], 3)

    def test_pending_rows_are_btc_only_and_ordered(self):
        self.assertTrue(ensure_delivery_state(self.db_path))
        # Add future BTC rows after the initial cursor.
        db = sqlite3.connect(self.db_path)
        db.execute(
            """INSERT INTO liquidations VALUES
            (4,'binance','BTCUSDT','linear_perpetual',1800000000300,1800000000301,
             'LONG','0.1','base_asset_units_usdm',NULL,NULL,90000,9000,'USDT')"""
        )
        db.commit()
        db.close()
        rows = pending_events(self.db_path, 3)
        self.assertEqual([row["id"] for row in rows], [4])
        self.assertEqual(rows[0]["symbol"], "BTCUSDT")

    def test_embed_preserves_exchange_price_semantics(self):
        bybit = event_embed({
            "id": 10, "exchange": "bybit", "symbol": "BTCUSDT",
            "liquidated_position_side": "LONG", "size_raw": "0.25",
            "size_unit": "exchange_reported_size_unit", "bankruptcy_price": 90000,
            "event_ts_ms": 1800000000000,
        })
        labels = {field["name"] for field in bybit["fields"]}
        self.assertIn("Bankruptcy price", labels)
        self.assertNotIn("Average execution price", labels)
        self.assertIn("LONG liquidation report", bybit["title"])

        hyperliquid = event_embed({
            "id": 11, "exchange": "hyperliquid", "symbol": "BTCUSDT",
            "liquidated_position_side": "SHORT", "size_raw": "0.5",
            "size_unit": "BTC", "avg_execution_price": 89900,
            "quote_notional": 44950, "quote_currency": "USD",
            "event_ts_ms": 1800000000000,
        })
        self.assertIn("Ironflow", hyperliquid["footer"]["text"])
        labels = {field["name"] for field in hyperliquid["fields"]}
        self.assertIn("Average execution price", labels)
        self.assertIn("Reported notional", labels)

    def test_batch_is_discord_safe_and_disables_mentions(self):
        events = [
            {"id": index, "exchange": "bybit", "symbol": "BTCUSDT",
             "liquidated_position_side": "LONG", "size_raw": "0.1",
             "size_unit": "reported"}
            for index in range(1, 13)
        ]
        payload = batch_payload(events)
        self.assertEqual(len(payload["embeds"]), 10)
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertIn("10 new BTC liquidation reports", payload["content"])

    def test_strict_delivery_requires_all_four_sources_healthy(self):
        all_healthy = {
            "bybit": {"state": "connected"},
            "binance": {"state": "connected"},
            "okx": {"state": "connected"},
            "hyperliquid": {"state": "connected"},
        }
        self.assertTrue(all_source_connections_healthy(all_healthy))
        partial = dict(all_healthy)
        partial["okx"] = {"state": "unavailable"}
        self.assertFalse(all_source_connections_healthy(partial))
        starting = dict(all_healthy)
        starting["hyperliquid"] = {"state": "starting"}
        self.assertFalse(all_source_connections_healthy(starting))
        self.assertFalse(all_source_connections_healthy({}))

    def test_source_health_uses_connection_heartbeats_not_event_frequency(self):
        now = int(time.time() * 1000)
        db = sqlite3.connect(self.db_path)
        for exchange in ("bybit", "binance", "okx", "hyperliquid"):
            db.execute(
                "INSERT INTO connection_events(timestamp_ms,exchange,event,endpoint,detail) VALUES(?,?,?,?,?)",
                (now - 30_000, exchange, "connected", "wss://example.test", "heartbeat ok"),
            )
        db.commit()
        db.close()

        snapshot = source_health_snapshot(self.db_path, now)
        self.assertEqual({item["state"] for item in snapshot.values()}, {"connected"})

        db = sqlite3.connect(self.db_path)
        db.execute(
            "INSERT INTO connection_events(timestamp_ms,exchange,event,endpoint,detail) VALUES(?,?,?,?,?)",
            (now, "binance", "disconnected_or_error", "wss://example.test", "test disconnect"),
        )
        db.commit()
        db.close()

        snapshot = source_health_snapshot(self.db_path, now)
        self.assertEqual(snapshot["binance"]["state"], "unavailable")
        self.assertEqual(snapshot["bybit"]["state"], "connected")

    def test_source_health_marks_stale_connection_as_unavailable(self):
        now = int(time.time() * 1000)
        db = sqlite3.connect(self.db_path)
        db.execute(
            "INSERT INTO connection_events(timestamp_ms,exchange,event,endpoint,detail) VALUES(?,?,?,?,?)",
            (now - 120_000, "okx", "connected", "wss://example.test", "old heartbeat"),
        )
        db.commit()
        db.close()
        snapshot = source_health_snapshot(self.db_path, now)
        self.assertEqual(snapshot["okx"]["state"], "unavailable")
        self.assertIn("No connection heartbeat", snapshot["okx"]["detail"])

    def test_discord_source_alerts_send_on_outage_and_recovery(self):
        now = int(time.time() * 1000)
        db = sqlite3.connect(self.db_path)
        for exchange in ("bybit", "binance", "okx", "hyperliquid"):
            db.execute(
                "INSERT INTO connection_events(timestamp_ms,exchange,event,endpoint,detail) VALUES(?,?,?,?,?)",
                (now, exchange, "connected", "wss://example.test", "healthy"),
            )
        db.execute(
            "INSERT INTO connection_events(timestamp_ms,exchange,event,endpoint,detail) VALUES(?,?,?,?,?)",
            (now, "bybit", "disconnected_or_error", "wss://example.test", "socket closed"),
        )
        db.commit()
        db.close()

        changes, message = prepare_source_status_alerts(self.db_path, now)
        self.assertIn("DATA UNAVAILABLE — BYBIT", message)
        self.assertIn("PUBLISHING PAUSED", message)
        self.assertIn("all four source connections", message)
        self.assertEqual(changes["bybit"], "unavailable")
        save_source_alert_states(self.db_path, changes)

        # No repeated alert while the source remains in the same state.
        changes, message = prepare_source_status_alerts(self.db_path, now)
        self.assertIsNone(message)
        self.assertEqual(changes, {})

        db = sqlite3.connect(self.db_path)
        db.execute(
            "INSERT INTO connection_events(timestamp_ms,exchange,event,endpoint,detail) VALUES(?,?,?,?,?)",
            (now + 1_000, "bybit", "connected", "wss://example.test", "reconnected"),
        )
        db.commit()
        db.close()

        changes, message = prepare_source_status_alerts(self.db_path, now + 1_000)
        self.assertIn("DATA RESTORED — BYBIT", message)
        self.assertIn("ALL SOURCE CONNECTIONS RESTORED", message)
        save_source_alert_states(self.db_path, changes)

    def test_discord_sender_heartbeat_marks_worker_health(self):
        ensure_delivery_state(self.db_path)
        touch_worker_heartbeat(self.db_path)
        health = discord_delivery_health(self.db_path, True)
        self.assertEqual(health["state"], "enabled")
        self.assertLess(health["worker_heartbeat_age_seconds"], 10)

        db = sqlite3.connect(self.db_path)
        db.execute(
            "UPDATE discord_worker_health SET last_heartbeat_ts_ms=? WHERE id=1",
            (int(time.time() * 1000) - 180_000,),
        )
        db.commit()
        db.close()
        health = discord_delivery_health(self.db_path, True)
        self.assertEqual(health["state"], "warning")
        self.assertIn("heartbeat is stale", health["last_error"])

    def test_delivery_cursor_and_health_survive_updates(self):
        ensure_delivery_state(self.db_path)
        record_failure(self.db_path, "temporary network issue")
        self.assertEqual(discord_delivery_health(self.db_path, True)["state"], "warning")
        record_success(self.db_path, 5)
        touch_worker_heartbeat(self.db_path)
        health = discord_delivery_health(self.db_path, True)
        self.assertEqual(health["state"], "enabled")
        self.assertEqual(health["last_delivered_event_id"], 5)
        self.assertIsNone(health["last_error"])
        self.assertEqual(discord_delivery_health(self.db_path, False), {
            "enabled": False, "state": "disabled"
        })


if __name__ == "__main__":
    unittest.main()
