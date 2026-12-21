import unittest

from market_collector import (
    BTC_SYMBOL,
    IRONFLOW_BTC_STREAM,
    normalize_binance_market,
    normalize_bybit_market,
    normalize_okx_market,
)


class BtcOnlyMarketNormalizerTests(unittest.TestCase):
    def test_bybit_keeps_only_btcusdt(self):
        payload = {"topic": "allLiquidation.BTCUSDT", "data": [
            {"T": 1000, "s": "BTCUSDT", "S": "Buy", "v": "0.1", "p": "90000"},
            {"T": 1001, "s": "ETHUSDT", "S": "Sell", "v": "3", "p": "2500"},
        ]}
        rows = normalize_bybit_market(payload, "*", 1100)
        self.assertEqual([row["symbol"] for row in rows], ["BTCUSDT"])
        self.assertEqual(rows[0]["liquidated_position_side"], "LONG")

    def test_binance_keeps_btc_usdm_and_rejects_altcoins_and_coin_m(self):
        btc = {"e": "forceOrder", "E": 1000, "st": 1, "o": {"s": "BTCUSDT", "S": "SELL", "T": 990, "z": "0.1", "ap": "90000"}}
        alt = {"e": "forceOrder", "E": 1001, "st": 1, "o": {"s": "ETHUSDT", "S": "SELL", "T": 991, "z": "2", "ap": "2500"}}
        coin_m = {"e": "forceOrder", "E": 1002, "st": 2, "o": {"s": "BTCUSD_PERP", "S": "SELL", "T": 992, "z": "5", "ap": "90000"}}
        self.assertEqual(len(normalize_binance_market(btc, "*", 1100)), 1)
        self.assertEqual(normalize_binance_market(alt, "*", 1100), [])
        self.assertEqual(normalize_binance_market(coin_m, "*", 1100), [])

    def test_okx_persists_only_btc_usdt_swap(self):
        payload = {"data": [
            {"instId": "BTC-USDT-SWAP", "instType": "SWAP", "details": [{"posSide": "long", "side": "sell", "sz": "3", "bkPx": "90000", "ts": "1000"}]},
            {"instId": "ETH-USDT-SWAP", "instType": "SWAP", "details": [{"posSide": "short", "side": "buy", "sz": "2", "bkPx": "2500", "ts": "1001"}]},
        ]}
        rows = normalize_okx_market(payload, "*", 1100)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["native_symbol"], "BTC-USDT-SWAP")

    def test_scope_and_hyperliquid_provider_endpoint_are_btc_only(self):
        self.assertEqual(BTC_SYMBOL, "BTCUSDT")
        self.assertIn("market=BTC", IRONFLOW_BTC_STREAM)


if __name__ == "__main__":
    unittest.main()
