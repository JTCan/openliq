import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from discord_webhook import ensure_delivery_state, touch_worker_heartbeat
from liq_collector import SCHEMA
from openliq_hosted_runtime import health_report, prune_old_records


VALID_WEBHOOK = "https://discord.com/api/webhooks/123456789/secret"


class HostedRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.database = Path(self.temp.name) / "openliq.sqlite3"

    def tearDown(self):
        self.temp.cleanup()

    def _create_schema(self):
        db = sqlite3.connect(self.database)
        db.executescript(SCHEMA)
        db.commit()
        db.close()

    def _set_sources_connected(self, now_ms: int):
        db = sqlite3.connect(self.database)
        for exchange in ("bybit", "binance", "okx", "hyperliquid"):
            db.execute(
                """
                INSERT INTO connection_events(timestamp_ms,exchange,event,endpoint,detail)
                VALUES(?,?,?,?,?)
                """,
                (now_ms, exchange, "connected", "wss://example.test", "heartbeat ok"),
            )
        db.commit()
        db.close()

    def test_health_is_degraded_while_sources_and_discord_are_starting(self):
        self._create_schema()
        report = health_report(self.database, webhook_url="")
        self.assertEqual(report["status"], "degraded")
        self.assertEqual(report["keyword"], "OPENLIQ_DATA_UNAVAILABLE")
        self.assertIn("Discord delivery worker is not healthy.", report["issues"])

    def test_health_is_healthy_when_all_sources_and_discord_are_healthy(self):
        self._create_schema()
        now = int(time.time() * 1000)
        self._set_sources_connected(now)
        self.assertTrue(ensure_delivery_state(self.database))
        touch_worker_heartbeat(self.database)

        report = health_report(self.database, webhook_url=VALID_WEBHOOK, now_ms=now)
        self.assertEqual(report["status"], "healthy")
        self.assertEqual(report["keyword"], "OPENLIQ_HEALTHY")
        self.assertEqual(report["unavailable_sources"], [])
        self.assertEqual(report["discord_webhook"]["state"], "enabled")

    def test_health_is_degraded_when_any_source_disconnects(self):
        self._create_schema()
        now = int(time.time() * 1000)
        self._set_sources_connected(now)
        db = sqlite3.connect(self.database)
        db.execute(
            """
            INSERT INTO connection_events(timestamp_ms,exchange,event,endpoint,detail)
            VALUES(?,?,?,?,?)
            """,
            (now + 1, "okx", "disconnected_or_error", "wss://example.test", "test failure"),
        )
        db.commit()
        db.close()
        ensure_delivery_state(self.database)
        touch_worker_heartbeat(self.database)

        report = health_report(self.database, webhook_url=VALID_WEBHOOK, now_ms=now + 1)
        self.assertEqual(report["status"], "degraded")
        self.assertEqual([row["exchange"] for row in report["unavailable_sources"]], ["okx"])

    def test_retention_only_deletes_old_events_already_delivered(self):
        now = int(time.time() * 1000)
        old = now - 20 * 86_400_000
        cutoff_id = 1
        db = sqlite3.connect(self.database)
        db.executescript(
            """
            CREATE TABLE liquidations (
                id INTEGER PRIMARY KEY,
                raw_frame_id INTEGER,
                event_ts_ms INTEGER,
                received_ts_ms INTEGER
            );
            CREATE TABLE raw_frames (
                id INTEGER PRIMARY KEY,
                received_ts_ms INTEGER
            );
            CREATE TABLE connection_events (
                id INTEGER PRIMARY KEY,
                timestamp_ms INTEGER
            );
            CREATE TABLE discord_delivery_state (
                id INTEGER PRIMARY KEY,
                last_event_id INTEGER NOT NULL
            );
            """
        )
        db.execute("INSERT INTO discord_delivery_state VALUES(1,?)", (cutoff_id,))
        db.execute("INSERT INTO raw_frames VALUES(1,?)", (old,))
        db.execute("INSERT INTO raw_frames VALUES(2,?)", (old,))
        db.execute("INSERT INTO raw_frames VALUES(3,?)", (now,))
        db.execute("INSERT INTO liquidations VALUES(1,1,?,?)", (old, old))
        db.execute("INSERT INTO liquidations VALUES(2,2,?,?)", (old, old))
        db.execute("INSERT INTO liquidations VALUES(3,3,?,?)", (now, now))
        db.execute("INSERT INTO connection_events VALUES(1,?)", (old,))
        db.execute("INSERT INTO connection_events VALUES(2,?)", (now,))
        db.commit()
        db.close()

        result = prune_old_records(self.database, retention_days=14, now_ms=now)

        db = sqlite3.connect(self.database)
        liquidation_ids = [row[0] for row in db.execute("SELECT id FROM liquidations ORDER BY id")]
        raw_ids = [row[0] for row in db.execute("SELECT id FROM raw_frames ORDER BY id")]
        connection_ids = [row[0] for row in db.execute("SELECT id FROM connection_events ORDER BY id")]
        db.close()

        self.assertEqual(result["liquidations"], 1)
        self.assertEqual(liquidation_ids, [2, 3])  # event 2 is old but not yet delivered
        self.assertEqual(raw_ids, [2, 3])  # still referenced raw frame is retained
        self.assertEqual(connection_ids, [2])


if __name__ == "__main__":
    unittest.main()
