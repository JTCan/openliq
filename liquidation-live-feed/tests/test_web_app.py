import importlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from liq_collector import SCHEMA


class WebAppTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "site.sqlite3"
        self.env_patch = patch.dict(os.environ, {"LIQ_DB_PATH": str(self.db_path), "LIQ_AUTOSTART": "0", "OPENLIQ_DISCORD_WEBHOOK_URL": ""})
        self.env_patch.start()
        import web_app
        self.module = importlib.reload(web_app)
        db = sqlite3.connect(self.db_path)
        try:
            db.executescript(SCHEMA)
            db.execute(
                "INSERT INTO raw_frames(received_ts_ms,exchange,endpoint,payload_json) VALUES(?,?,?,?)",
                (1_800_000_000_000, "binance", "wss://example.test", "{}"),
            )
            raw_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            db.execute(
                """INSERT INTO liquidations(
                    raw_frame_id,exchange,symbol,native_symbol,market_type,event_ts_ms,received_ts_ms,
                    liquidated_position_side,order_side,exchange_side,size_raw,size_value,size_unit,
                    bankruptcy_price,liquidation_mark_price,avg_execution_price,quote_notional,
                    quote_currency,classification_method,event_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (raw_id, "binance", "BTCUSDT", "BTCUSDT", "linear_perpetual", 1_800_000_000_000,
                 1_800_000_000_000, "LONG", "SELL", "SELL", "0.1", 0.1, "base_asset_units_usdm",
                 None, None, 90000.0, 9000.0, "USDT", "inferred_from_binance_liquidation_order_side", "{}"),
            )
            # Simulate legacy altcoin rows from the earlier all-market build.
            db.execute(
                "INSERT INTO raw_frames(received_ts_ms,exchange,endpoint,payload_json) VALUES(?,?,?,?)",
                (1_800_000_000_001, "bybit", "wss://example.test", "{}"),
            )
            alt_raw_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            db.execute(
                """INSERT INTO liquidations(
                    raw_frame_id,exchange,symbol,native_symbol,market_type,event_ts_ms,received_ts_ms,
                    liquidated_position_side,order_side,exchange_side,size_raw,size_value,size_unit,
                    bankruptcy_price,liquidation_mark_price,avg_execution_price,quote_notional,
                    quote_currency,classification_method,event_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (alt_raw_id, "bybit", "ETHUSDT", "ETHUSDT", "linear_perpetual", 1_800_000_000_001,
                 1_800_000_000_001, "SHORT", None, "Sell", "1", 1.0, "reported",
                 2500.0, None, None, None, None, "bybit_documented_position_side_field", "{}"),
            )
            db.commit()
        finally:
            db.close()
        self.client = TestClient(self.module.app)

    def tearDown(self):
        self.client.close()
        self.env_patch.stop()
        self.temp.cleanup()

    def test_summary_keeps_notional_by_quote_currency(self):
        response = self.client.get("/api/summary")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["total_stored_reports"], 1)
        self.assertEqual(data["binance_usdm_reported_notional_24h"]["USDT"], 9000.0)

    def test_event_symbol_and_side_filters(self):
        response = self.client.get("/api/events?symbol=BTCUSDT&side=LONG")
        self.assertEqual(response.status_code, 200)
        events = response.json()["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["symbol"], "BTCUSDT")

    def test_live_websocket_sends_health_packet(self):
        with self.client.websocket_connect("/ws/live") as websocket:
            packet = websocket.receive_json()
            self.assertEqual(packet["type"], "health")
            self.assertEqual({item["exchange"] for item in packet["data"]}, {"bybit", "binance", "okx", "hyperliquid"})
            websocket.send_text("ping")

    def test_discord_webhook_is_disabled_without_secret(self):
        health = self.client.get("/api/health").json()
        self.assertEqual(health["discord_webhook"], {"enabled": False, "state": "disabled"})

    def test_uptime_endpoint_reports_degraded_without_healthy_sources(self):
        response = self.client.get("/api/uptime")
        self.assertEqual(response.status_code, 503)
        data = response.json()
        self.assertEqual(data["status"], "degraded")
        self.assertEqual(data["keyword"], "OPENLIQ_DATA_UNAVAILABLE")

    def test_csv_export_includes_captured_tape(self):
        response = self.client.get("/api/export.csv?symbol=BTC")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response.headers["content-type"])
        self.assertIn("BTCUSDT", response.text)
        self.assertIn("event_json", response.text.splitlines()[0])

    def test_legacy_altcoins_are_hidden_from_btc_api_and_export(self):
        events = self.client.get("/api/events?limit=500").json()["events"]
        self.assertTrue(events)
        self.assertEqual({row["symbol"] for row in events}, {"BTCUSDT"})
        self.assertEqual(self.client.get("/api/events?symbol=ETHUSDT").json()["events"], [])
        health = self.client.get("/api/health").json()
        self.assertEqual(health["unique_symbols_seen"], 1)
        self.assertEqual(health["legacy_non_btc_rows_hidden"], 1)
        exported = self.client.get("/api/export.csv").text
        self.assertIn("BTCUSDT", exported)
        self.assertNotIn("ETHUSDT", exported)

    def test_dashboard_is_served(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("OPENLIQ", response.text)


if __name__ == "__main__":
    unittest.main()
