import asyncio
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from liq_collector import normalize_binance, normalize_bybit, normalize_hyperliquid, normalize_okx, parse_args, sqlite_writer, to_okx_inst_id


class NormalizationTests(unittest.TestCase):
    def test_bybit_all_liquidation_uses_documented_position_side(self):
        payload = {
            "topic": "allLiquidation.BTCUSDT",
            "ts": 1739502303204,
            "data": [
                {"T": 1739502302929, "s": "BTCUSDT", "S": "Buy", "v": "0.25", "p": "90000"},
                {"T": 1739502302930, "s": "BTCUSDT", "S": "Sell", "v": "0.10", "p": "90100"},
            ],
        }
        rows = normalize_bybit(payload, "BTCUSDT", 1739502304000)
        self.assertEqual([r["liquidated_position_side"] for r in rows], ["LONG", "SHORT"])
        self.assertEqual(rows[0]["bankruptcy_price"], 90000.0)
        self.assertIsNone(rows[0]["avg_execution_price"])
        self.assertIsNone(rows[0]["quote_notional"])
        self.assertEqual(rows[0]["size_unit"], "exchange_reported_size_unit")

    def test_binance_uses_filled_quantity_and_average_execution_price(self):
        payload = {
            "e": "forceOrder", "E": 1739502303204,
            "o": {
                "s": "BTCUSDT", "S": "SELL", "T": 1739502303000,
                "q": "0.50", "z": "0.40", "ap": "90000"
            },
        }
        rows = normalize_binance(payload, "BTCUSDT", 1739502304000)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["liquidated_position_side"], "LONG")
        self.assertEqual(rows[0]["classification_method"], "inferred_from_binance_liquidation_order_side")
        self.assertEqual(rows[0]["size_value"], 0.4)
        self.assertEqual(rows[0]["quote_notional"], 36000.0)
        self.assertEqual(rows[0]["quote_currency"], "USDT")

    def test_binance_does_not_treat_current_pair_symbol_field_as_position_side(self):
        payload = {
            "e": "forceOrder", "E": 120,
            "o": {"s": "BTCUSDT", "S": "BUY", "T": 100, "z": "0.1", "ap": "90000"},
            "ps": "BTCUSDT", "st": 1,
        }
        rows = normalize_binance(payload, "BTCUSDT", 200)
        self.assertEqual(rows[0]["liquidated_position_side"], "SHORT")
        self.assertEqual(rows[0]["classification_method"], "inferred_from_binance_liquidation_order_side")

    def test_okx_uses_contract_units_and_does_not_invent_notional(self):
        payload = {
            "arg": {"channel": "liquidation-orders", "instType": "SWAP"},
            "data": [{
                "instId": "BTC-USDT-SWAP", "instType": "SWAP", "uly": "BTC-USDT",
                "details": [{"bkLoss": "0", "bkPx": "90100", "posSide": "long", "side": "sell", "sz": "12", "ts": "1739502303000"}]
            }],
        }
        rows = normalize_okx(payload, "BTCUSDT", 1739502304000)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["liquidated_position_side"], "LONG")
        self.assertEqual(rows[0]["size_unit"], "contracts")
        self.assertEqual(rows[0]["liquidation_mark_price"], 90100.0)
        self.assertIsNone(rows[0]["bankruptcy_price"])
        self.assertIsNone(rows[0]["quote_notional"])

    def test_okx_net_mode_classification_is_marked_as_inferred(self):
        payload = {
            "data": [{"instId": "BTC-USDT-SWAP", "details": [
                {"posSide": "net", "side": "buy", "sz": "1", "ts": "123"}
            ]}]
        }
        row = normalize_okx(payload, "BTCUSDT", 200)[0]
        self.assertEqual(row["liquidated_position_side"], "SHORT")
        self.assertEqual(row["classification_method"], "inferred_from_okx_net_order_side")

    def test_hyperliquid_index_maps_closing_fill_side_and_notional(self):
        payload = {
            "provider": "ironflow",
            "sse_id": "1793206626182-154",
            "sse_event": "liquidation",
            "data": {
                "market": "BTC-PERP", "timestamp": 1793206626182,
                "address": "0x123", "side": "sell", "price": "90000",
                "size": "0.25", "hash": "0xabc", "block_number": 1234,
                "detection_method": "native",
            },
        }
        rows = normalize_hyperliquid(payload, "BTCUSDT", 1793206686182)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["exchange"], "hyperliquid")
        self.assertEqual(row["symbol"], "BTCUSDT")
        self.assertEqual(row["native_symbol"], "BTC-PERP")
        self.assertEqual(row["liquidated_position_side"], "LONG")
        self.assertEqual(row["size_unit"], "BTC")
        self.assertEqual(row["avg_execution_price"], 90000.0)
        self.assertEqual(row["quote_notional"], 22500.0)
        self.assertEqual(row["quote_currency"], "USD")
        self.assertIn('"provider_event_id":"1793206626182-154"', row["event_json"])

    def test_hyperliquid_buy_closes_short_and_non_btc_is_rejected(self):
        short = normalize_hyperliquid({"market": "BTC", "side": "buy", "price": "90000", "size": "0.1", "timestamp": 5}, "BTCUSDT", 10)[0]
        self.assertEqual(short["liquidated_position_side"], "SHORT")
        self.assertEqual(normalize_hyperliquid({"market": "ETH-PERP", "side": "sell", "price": "1", "size": "1"}, "BTCUSDT", 10), [])

    def test_symbol_mapping(self):
        self.assertEqual(to_okx_inst_id("BTCUSDT"), "BTC-USDT-SWAP")
        self.assertEqual(to_okx_inst_id("BTCUSDC"), "BTC-USDC-SWAP")

    def test_exchange_symbol_filtering(self):
        payload = {"topic": "allLiquidation.ETHUSDT", "data": [
            {"T": 1, "s": "ETHUSDT", "S": "Buy", "v": "1", "p": "1"}
        ]}
        self.assertEqual(normalize_bybit(payload, "BTCUSDT", 2), [])

    def test_legacy_cli_rejects_non_btc_symbols(self):
        with patch("sys.argv", ["liq_collector.py", "--symbol", "ETHUSDT"]):
            with self.assertRaises(SystemExit) as raised:
                parse_args()
        self.assertEqual(raised.exception.code, 2)


class PersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_raw_frame_and_normalized_event_are_saved(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "test.sqlite3"
            queue = asyncio.Queue()
            event = normalize_bybit({
                "topic": "allLiquidation.BTCUSDT",
                "data": [{"T": 123, "s": "BTCUSDT", "S": "Buy", "v": "0.2", "p": "90000"}],
            }, "BTCUSDT", 456)[0]
            await queue.put({
                "kind": "frame", "received_ts_ms": 456, "exchange": "bybit",
                "endpoint": "wss://example.invalid", "payload_json": '{"raw":true}',
                "events": [event],
            })
            await queue.put(None)
            await sqlite_writer(queue, db_path)

            db = sqlite3.connect(db_path)
            try:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM raw_frames").fetchone()[0], 1)
                row = db.execute(
                    "SELECT exchange, symbol, liquidated_position_side, bankruptcy_price, liquidation_mark_price FROM liquidations"
                ).fetchone()
                self.assertEqual(row, ("bybit", "BTCUSDT", "LONG", 90000.0, None))
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
