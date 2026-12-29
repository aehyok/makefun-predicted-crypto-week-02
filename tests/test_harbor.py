"""Offline safety and strategy tests. No credentials; all sockets forbidden."""
from contextlib import redirect_stdout
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
import io
import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError
from http.client import HTTPMessage

from python import main as bot

TMP = os.environ.get("TMPDIR", "/home/box/.hermes/cache/scratch")
NOW = bot.stamp("2026-12-29T12:00:00Z")
BTC = "BTC-PERP.HYPERLIQUID"
ETH = "ETH-PERP.HYPERLIQUID"


def bars(drift=0.0009, count=bot.MIN_HISTORY, now=NOW):
    prices = [100 * math.exp(drift * i + 0.003 * math.sin(i * 1.4)) for i in range(count)]
    return [bot.Candle(int(now // bot.HOUR) * bot.HOUR - (count - i) * bot.HOUR, p, p * 1.002, p * 0.998, p, 10.0) for i, p in enumerate(prices)]


def signal(direction=1, **changes):
    trend = changes.get("regime", "trend") == "trend"
    return replace(bot.Signal(direction, "trend", 0.9, 0.025, 0.02, True, 1.0, 0.5, 0.5, direction * 0.65 if trend else 0.0, direction if trend else 0, int(NOW) - bot.HOUR), **changes)


def instrument(symbol=BTC, **changes):
    return replace(bot.Instrument(symbol, Decimal("0.00001"), Decimal("0.00001"), 1.0, True, False, True), **changes)


def account(equity=10000) -> dict:
    return {"equity": str(equity), "cash": str(equity), "starting_cash": "10000", "buying_power": str(equity * 5), "fees_total": "0", "agent_id": "offline-agent", "as_of": bot.utc(NOW)}


def position(qty="5.000000000000001", price: float = 100, symbol=BTC):
    return {"symbol": symbol, "asset_class": "crypto", "qty": qty, "avg_cost": str(price), "mark_price": str(price), "marked_at": bot.utc(NOW), "opened_at": bot.utc(NOW - 6 * bot.HOUR)}


class OfflineCase(unittest.TestCase):
    def setUp(self):
        self.socket_patch = patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden in unit tests"))
        self.socket_patch.start()
        self.addCleanup(self.socket_patch.stop)
        self.temp = tempfile.TemporaryDirectory(dir=TMP)
        self.addCleanup(self.temp.cleanup)
        self.cfg = bot.Config("abcdef12", Path(self.temp.name) / "state.json", symbols=(BTC, ETH))
        self.state = bot.fresh_state(self.cfg, account(), NOW)
        self.quotes = {s: bot.Quote(100, 0.0001, 0, NOW) for s in self.cfg.symbols}
        self.instruments = {s: instrument(s) for s in self.cfg.symbols}
        self.signals = {s: signal() for s in self.cfg.symbols}
        self.output = io.StringIO()
        self.quiet = redirect_stdout(self.output)
        self.quiet.__enter__()
        self.addCleanup(self.quiet.__exit__, None, None, None)

    def plan(self, positions=None, scale=1, now=NOW):
        return bot.plan_orders(self.cfg, self.state, account(), positions or {}, self.instruments, self.signals, self.quotes, now, scale)


class SignalTests(OfflineCase):
    def test_completed_history_first_cycle_and_both_trend_directions(self):
        for drift, direction in ((0.002, 1), (-0.002, -1)):
            history = bot.validate_candles(bars(drift), NOW)
            result = bot.compute_signal(history)
            self.assertEqual(result.regime, "trend")
            self.assertEqual(result.direction, direction)
            self.assertGreater(result.daily_vol, 0)

    def test_flat_market_has_no_normal_trade(self):
        result = bot.compute_signal(bars(0))
        self.assertEqual(result.regime, "trend")
        self.assertEqual(result.direction, 0)
        self.assertFalse(result.eligible)

    def test_forming_bar_is_ignored(self):
        history = bars()
        forming = replace(history[-1], t=int(NOW), c=1e99)
        self.assertEqual(bot.validate_candles(history + [forming], NOW), history)

    def test_missing_stale_duplicate_nan_and_bad_bounds_rejected(self):
        cases = [bars()[:-1], bars()[:100], bars()[:200] + bars()[201:], bars() + [bars()[-1]], bars()[:-1] + [replace(bars()[-1], c=float("nan"))], bars()[:-1] + [replace(bars()[-1], h=1)]]
        for history in cases:
            with self.subTest(length=len(history)), self.assertRaises(bot.SafetyError):
                bot.validate_candles(history, NOW)

    def test_overextension_and_shock_disable_entries(self):
        history = bars()
        last = history[-1]
        history[-1] = replace(last, o=last.c * 1.15, c=last.c * 1.15, h=last.c * 1.16, l=last.c * 1.14)
        result = bot.compute_signal(history)
        self.assertFalse(result.eligible)
        self.assertLess(result.shock, 1)

    def test_mean_reversion_entries_are_disabled(self):
        for sign in (1, -1):
            history = bars(0)
            phase = math.pi / 2 - 2 * math.pi * (len(history) - 1) / 24
            for i, c in enumerate(history):
                p = 100 + sign * 2 * math.sin(2 * math.pi * i / 24 + phase)
                if i == len(history) - 1:
                    p += sign * 0.6
                history[i] = replace(c, o=p, c=p, h=p * 1.002, l=p * 0.998)
            sig = bot.compute_signal(history)
            self.assertEqual(sig.regime, "trend")
            self.assertEqual(sig.direction, 0)
            self.assertFalse(sig.eligible)


class SizingTests(OfflineCase):
    def test_inverse_vol_and_correlation_target(self):
        signals = {f"{c}-PERP.HYPERLIQUID": signal(daily_vol=v) for c, v in zip(bot.DEFAULT_COINS, (0.02, 0.03, 0.04, 0.05, 0.06, 0.07, 0.08))}
        quotes = {s: bot.Quote(100, 0.0001, 0, NOW) for s in signals}
        weights = bot.size_targets(signals, quotes)
        self.assertLessEqual(sum(abs(w) for w in weights.values()), bot.GROSS_CAP)
        self.assertTrue(all(abs(w) <= bot.ASSET_CAP for w in weights.values()))
        self.assertLessEqual(bot.portfolio_vol(weights, signals), bot.VOL_TARGET + 1e-12)
        self.assertGreater(weights[BTC], weights[ETH])

    def test_short_is_signed_without_hedge_discount(self):
        mixed = {BTC: signal(-1), ETH: signal(1)}
        weights = bot.size_targets(mixed, self.quotes)
        self.assertLess(weights[BTC], 0)
        self.assertEqual(bot.portfolio_vol(weights, mixed), bot.portfolio_vol({s: abs(v) for s, v in weights.items()}, mixed))

    def test_bad_spread_low_edge_and_adverse_funding_block_entries(self):
        for q, sig in [(bot.Quote(100, 0.01, 0, NOW), signal()), (self.quotes[BTC], signal(edge=0.0001)), (bot.Quote(100, 0.0001, 0.01, NOW), signal())]:
            self.assertNotIn(BTC, bot.size_targets({BTC: sig}, {BTC: q}))

    def test_range_and_shock_are_smaller_even_for_one_asset(self):
        normal = abs(bot.size_targets({BTC: signal()}, self.quotes)[BTC])
        ranging = abs(bot.size_targets({BTC: signal(regime="range", strength=0.3)}, self.quotes)[BTC])
        shock = abs(bot.size_targets({BTC: signal(shock=0.35)}, self.quotes)[BTC])
        self.assertLess(ranging, normal)
        self.assertLess(shock, normal)

    def test_rounding_and_instrument_minimum(self):
        inst = instrument(increment=Decimal("0.003"), minimum=Decimal("0.006"))
        self.assertEqual(bot.round_quantity("0.0119", inst), "0.009")
        self.instruments = {BTC: instrument(minimum=Decimal("1000000"))}
        self.assertFalse(self.plan())


class RiskAndPlanningTests(OfflineCase):
    def test_daily_loss_latches_then_resets_on_utc_day(self):
        dd, scale = bot.risk_guards(self.state, 9870, NOW)
        self.assertEqual(scale, 0)
        self.assertTrue(self.state["daily_halt"])
        self.assertEqual(bot.risk_guards(self.state, 10000, NOW + 60)[1], 0)
        self.assertGreater(bot.risk_guards(self.state, 10000, NOW + 86400)[1], 0)

    def test_drawdown_tiers_and_persistent_hard_halt(self):
        self.state["day_equity"] = 9700
        self.assertEqual(bot.risk_guards(self.state, 9840, NOW)[1], 0.5)
        self.assertEqual(bot.risk_guards(self.state, 9740, NOW)[1], 0.25)
        self.assertEqual(bot.risk_guards(self.state, 9640, NOW)[1], 0)
        self.assertEqual(self.state["halt"], "hard_drawdown")
        self.assertEqual(bot.risk_guards(self.state, 11000, NOW + 86400)[1], 0)

    def test_liquidation_permanently_halts(self):
        bot.risk_guards(self.state, 10000, NOW, True)
        self.assertEqual(bot.risk_guards(self.state, 11000, NOW + 86400)[1], 0)
        self.assertEqual(self.state["halt"], "liquidation")

    def test_halt_exact_closes_both_long_and_short_with_no_signal(self):
        self.signals, self.quotes = {}, {}
        for qty, side in (("5.000000000000001", "sell"), ("-5.000000000000001", "buy")):
            intent = self.plan({BTC: position(qty)}, scale=0)[0]
            self.assertEqual(intent.qty, "5.000000000000001")
            self.assertEqual(intent.side, side)
            self.assertEqual(intent.effect, "close")

    def test_stops_override_holding_period_budget_and_cooldown(self):
        pos = position()
        pos["opened_at"] = bot.utc(NOW - 60)
        self.quotes[BTC] = bot.Quote(94, 0.01, 0, NOW)
        self.state["turnover"][bot.utc(NOW)[:10]] = 999999
        self.state["cooldowns"][BTC] = NOW + bot.HOUR
        intent = self.plan({BTC: pos})[0]
        self.assertEqual(intent.symbol, BTC)
        self.assertEqual(intent.reason, "stop_loss")
        self.assertGreaterEqual(self.state["cooldowns"][BTC], NOW + bot.STOP_COOLDOWN)

    def test_trailing_stop(self):
        pos = position(price=95)
        self.quotes[BTC] = bot.Quote(105, 0.0001, 0, NOW)
        bot.position_risk(self.state, BTC, pos, 105, signal(), NOW)
        self.assertEqual(bot.position_risk(self.state, BTC, pos, 101, signal(), NOW + 60), "trailing_stop")

    def test_reversals_close_before_opening(self):
        self.signals[BTC] = signal(-1)
        pos = position()
        for hour in range(3):
            self.signals[BTC] = signal(-1, bar=int(NOW) - bot.HOUR + hour * bot.HOUR)
            self.assertFalse(any(i.symbol == BTC for i in self.plan({BTC: pos}, now=NOW + hour * bot.HOUR)))
        self.signals[BTC] = signal(-1, bar=int(NOW) + 2 * bot.HOUR)
        intents = self.plan({BTC: pos}, now=NOW + 3 * bot.HOUR)
        btc = [i for i in intents if i.symbol == BTC]
        self.assertEqual(len(btc), 1)
        self.assertEqual(btc[0].effect, "close")
        self.assertEqual(btc[0].qty, "5.000000000000001")

    def test_participation_never_overrides_risk_or_cooldown(self):
        self.assertFalse(self.plan(scale=0))
        self.state["cooldowns"][BTC] = NOW + bot.HOUR
        self.assertFalse(any(i.symbol == BTC for i in self.plan()))
        self.signals[ETH] = signal(eligible=False)
        self.assertFalse(self.plan())

    def test_opening_caps_cash_reserve_and_turnover(self):
        for intent in self.plan():
            self.assertLessEqual(intent.notional, 2000)
            self.assertLessEqual(intent.notional, 1300)
        self.state["turnover"][bot.utc(NOW)[:10]] = 7500
        self.assertFalse(self.plan())

    def test_close_only_blocks_new_opening_but_allows_close(self):
        self.instruments[BTC] = instrument(close_only=True)
        self.assertFalse(any(i.symbol == BTC for i in self.plan()))
        close = [i for i in self.plan({BTC: position()}) if i.symbol == BTC][0]
        self.assertEqual(close.reason, "instrument_close_only")

    def test_no_open_without_both_history_and_live_quote(self):
        self.signals = {}
        self.assertFalse(self.plan())
        self.signals = {BTC: signal()}
        self.quotes = {}
        self.assertFalse(self.plan())

    def test_range_time_exit(self):
        pos = position()
        pos["opened_at"] = bot.utc(NOW - 19 * bot.HOUR)
        self.signals[BTC] = signal(regime="range", z=-2)
        result = [i for i in self.plan({BTC: pos}) if i.symbol == BTC][0]
        self.assertEqual(result.reason, "range_exit")

    def test_deadband_and_min_holding(self):
        self.state["fills"] = [{"id": str(i), "at": bot.utc(NOW)} for i in range(12)]
        pos = position("12.5")
        pos["opened_at"] = bot.utc(NOW - 30)
        self.assertFalse(any(i.symbol == BTC for i in self.plan({BTC: pos})))


class PersistenceTests(OfflineCase):
    def test_atomic_round_trip_and_mode(self):
        store = bot.Store(self.cfg.state_path)
        store.save(self.state)
        self.assertEqual(store.load(), self.state)
        self.assertEqual(self.cfg.state_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.cfg.state_path.parent.iterdir()], ["state.json"])

    def test_corrupt_and_incomplete_state_fail_closed(self):
        for text in ("{", "{}", json.dumps({**self.state, "peak": -1}), json.dumps({**self.state, "counter": "1"})):
            self.cfg.state_path.write_text(text)
            with self.assertRaises(bot.SafetyError):
                bot.Store(self.cfg.state_path).load()

    def test_failed_replace_keeps_previous_state(self):
        store = bot.Store(self.cfg.state_path)
        store.save(self.state)
        changed = {**self.state, "counter": 99}
        with patch.object(bot.os, "replace", side_effect=OSError("test")):
            with self.assertRaises(OSError):
                store.save(changed)
        saved = store.load()
        assert saved is not None
        self.assertEqual(saved["counter"], 0)

    def test_single_instance_lock(self):
        store = bot.Store(self.cfg.state_path)
        with store.locked():
            with self.assertRaises(bot.SafetyError):
                with bot.Store(self.cfg.state_path).locked():
                    pass

    def test_config_rejects_uppercase_invalid_tag_and_repo_state(self):
        for commit in ("ABCDEF12", "", "abcdef123", "abcdef1g"):
            with self.assertRaises(bot.SafetyError):
                replace(self.cfg, commit8=commit)
        with self.assertRaises(bot.SafetyError):
            replace(self.cfg, state_path=bot.REPO / "state.json")
        with self.assertRaises(bot.SafetyError):
            replace(self.cfg, symbols=("BTC-USD",))


class FakeAPI:
    def __init__(self):
        self.sent, self.cancelled = [], []
        self.orders = []
        self.error: bot.APIError | None = None
        self.on_send: Callable | None = None

    def post_order(self, body):
        self.sent.append(dict(body))
        if self.on_send:
            self.on_send(body)
        if self.error:
            raise self.error
        order = {**body, "id": "offline-order", "status": "accepted", "filled_qty": "0"}
        self.orders = [order]
        return {"order": order}

    def get(self, path):
        return {"items": self.orders, "has_more": False}

    def cancel(self, order_id):
        self.cancelled.append(order_id)
        return self.orders[0]


class ExecutionTests(OfflineCase):
    def engine(self, dry=False):
        cfg = replace(self.cfg, dry=dry)
        store = bot.Store(cfg.state_path)
        store.save(self.state)
        api = FakeAPI()
        engine = bot.Engine(cfg, api, None, store)
        return engine, api

    def intent(self):
        return bot.Intent(BTC, "buy", "1.00000", "open", 100, "rebalance")

    def test_tag_counter_and_body_durable_before_post(self):
        engine, api = self.engine()
        def check(body):
            saved = engine.store.load()
            assert saved is not None
            self.assertEqual(saved["counter"], 1)
            self.assertEqual(saved["pending"]["body"], body)
        api.on_send = check
        engine.submit(self.intent(), NOW)
        self.assertEqual(api.sent[0]["client_order_id"], "mf1.abcdef12.1")
        bot.validate_order(api.sent[0])
        self.assertEqual(set(api.sent[0]), {"client_order_id", "symbol", "asset_class", "side", "type", "qty", "time_in_force", "position_effect"})
        with self.assertRaises(bot.SafetyError):
            engine.submit(self.intent(), NOW)

    def test_timeout_then_lookup_does_not_duplicate_order(self):
        engine, api = self.engine()
        api.error = bot.APIError()
        engine.submit(self.intent(), NOW)
        body = api.sent[0]
        api.orders = [{**body, "id": "offline-order", "status": "filled", "filled_qty": "1"}]
        engine = bot.Engine(self.cfg, api, None, engine.store)
        engine.reconcile(NOW + 60, True)
        self.assertIsNone(engine.state["pending"])
        self.assertEqual(len(api.sent), 1)
        self.assertEqual(engine.state["counter"], 1)

    def test_absent_order_replays_identical_id_and_body(self):
        engine, api = self.engine()
        api.error = bot.APIError()
        engine.submit(self.intent(), NOW)
        api.error = None
        engine.reconcile(NOW + 60, True)
        self.assertEqual(api.sent[0], api.sent[1])
        self.assertEqual(engine.state["counter"], 1)

    def test_no_replay_when_risk_changed_or_order_old(self):
        engine, api = self.engine()
        api.error = bot.APIError()
        engine.submit(self.intent(), NOW)
        engine.reconcile(NOW + 60, False)
        engine.reconcile(NOW + 600, True)
        self.assertEqual(len(api.sent), 1)
        self.assertIsNone(engine.state["pending"])
        self.assertEqual(len(engine.state["uncertain"]), 1)
        self.assertEqual(engine.state["halt"], "")
        self.assertEqual(bot.risk_guards(engine.state, 10000, NOW + 600)[1], 0)

    def test_partial_fill_keeps_pending_then_terminal_cancel_releases(self):
        engine, api = self.engine()
        engine.submit(self.intent(), NOW)
        api.orders[0].update(status="partially_filled", filled_qty="0.4")
        engine.reconcile(NOW + 60, True)
        self.assertIsNotNone(engine.state["pending"])
        engine.reconcile(NOW + 240, False)
        self.assertEqual(api.cancelled, ["offline-order"])
        self.assertIsNone(engine.state["pending"])
        self.assertEqual(len(engine.state["uncertain"]), 1)
        api.orders[0]["status"] = "cancelled"
        engine.reconcile_uncertain(NOW + 300)
        self.assertFalse(engine.state["uncertain"])
        self.assertIn(BTC, engine.state["last_trade"])

    def test_refused_order_and_429_retry_after(self):
        for error, pending in ((bot.APIError(422), False), (bot.APIError(429, 360), True)):
            engine, api = self.engine()
            api.error = error
            engine.submit(self.intent(), NOW)
            self.assertEqual(engine.state["pending"] is not None, pending)
            if pending:
                self.assertGreaterEqual(engine.state["pending"]["retry_at"], NOW + 360)
                engine.reconcile(NOW + 60, True)
                self.assertEqual(len(api.sent), 1)

    def test_dry_run_never_writes_order_or_advances_counter(self):
        engine, api = self.engine(True)
        engine.submit(self.intent(), NOW)
        self.assertEqual(api.sent, [])
        self.assertEqual(engine.state["counter"], 0)
        self.assertIsNone(engine.state["pending"])

    def test_outside_window_never_places(self):
        engine, api = self.engine()
        engine.submit(self.intent(), self.cfg.start - 1)
        engine.submit(self.intent(), self.cfg.end)
        self.assertFalse(api.sent)

    def test_fills_deduplicated_and_real_window_timestamps_counted(self):
        engine, _ = self.engine()
        fill = {"id": "offline-fill", "seq": 10, "asset_class": "crypto", "filled_at": bot.utc(NOW), "qty": "2", "price": "100"}
        engine.ingest_fills([fill, fill])
        self.assertEqual(len(engine.state["fills"]), 1)
        self.assertEqual(engine.state["turnover"][bot.utc(NOW)[:10]], 200)
        self.assertEqual(engine.state["fill_cursor"], 10)
        engine.ingest_fills([{**fill, "id": "liquidation-test", "seq": 11, "liquidation": True}])
        self.assertEqual(engine.state["halt"], "liquidation")

    def test_pagination_uses_one_advancing_after_parameter(self):
        class Pages:
            def __init__(self):
                self.paths = []
            def get(self, path):
                self.paths.append(path)
                after = parse_qs(urlsplit(path).query)["after"]
                if len(after) != 1:
                    raise AssertionError("duplicate after cursor")
                if after == ["0"]:
                    return {"items": [{"seq": 5}], "has_more": True, "next_cursor": 5}
                return {"items": [{"seq": 8}], "has_more": False}
        api = Pages()
        self.assertEqual(bot.paged(api, "/v1/fills?limit=500&after=0", "after", "seq"), [{"seq": 5}, {"seq": 8}])

    def test_retry_after_numeric_and_date(self):
        self.assertEqual(bot.retry_delay("60"), 60)
        self.assertEqual(bot.retry_delay("Tue, 29 Dec 2026 12:01:00 GMT", NOW), 60)
        self.assertEqual(bot.retry_delay("bad"), 0)

    def test_user_agent_and_no_redirect(self):
        opener = Mock()
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b"{}"
        opener.open.return_value = response
        bot.HTTP(opener=opener).request("https://example.invalid/public")
        request = opener.open.call_args.args[0]
        self.assertIn("Harbor", request.get_header("User-agent"))
        self.assertIsNone(request.get_header("Authorization"))
        self.assertIsNone(bot.NoRedirect().redirect_request(Mock(), Mock(), 302, "redirect", Mock(), "https://example.invalid"))

    def test_http_429_waits_for_retry_after_without_body_logging(self):
        stop, opener, response = Mock(), Mock(), Mock()
        stop.is_set.return_value = False
        stop.wait.return_value = False
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b"{}"
        headers = HTTPMessage()
        headers["Retry-After"] = "7"
        refused = HTTPError("https://example.invalid", 429, "rate limited", headers, io.BytesIO(b"offline error body"))
        opener.open.side_effect = [refused, response]
        bot.HTTP(stop=stop, opener=opener).request("https://example.invalid")
        stop.wait.assert_called_once_with(7)
        self.assertNotIn("offline error body", self.output.getvalue())

    def test_paper_client_dry_and_window_guards_precede_network(self):
        http = Mock()
        dry = bot.PaperAPI(replace(self.cfg, dry=True), None, http)
        with self.assertRaises(bot.SafetyError):
            dry.post_order({})
        with self.assertRaises(bot.SafetyError):
            dry.cancel("offline-order")
        client = bot.PaperAPI(self.cfg, None, http)
        valid = {"client_order_id": "mf1.abcdef12.1", "symbol": BTC, "asset_class": "crypto", "side": "buy", "type": "market", "qty": "1", "time_in_force": "gtc", "position_effect": "open"}
        with patch.object(bot.time, "time", return_value=self.cfg.end):
            with self.assertRaises(bot.SafetyError):
                client.post_order(valid)
        http.request.assert_not_called()

    def test_submit_cannot_bypass_opening_cap_or_halt(self):
        engine, api = self.engine()
        with self.assertRaises(bot.SafetyError):
            engine.submit(replace(self.intent(), notional=2100), NOW)
        engine.state["halt"] = "hard_drawdown"
        with self.assertRaises(bot.SafetyError):
            engine.submit(self.intent(), NOW)
        self.assertEqual(engine.state["counter"], 0)
        self.assertFalse(api.sent)


if __name__ == "__main__":
    unittest.main()
