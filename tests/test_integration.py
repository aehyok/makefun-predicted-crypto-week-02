"""Full-cycle mock-ledger regressions and isolated sandbox copy checks."""
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from test_harbor import OfflineCase, FakeAPI, bars, signal, position, instrument, account, NOW, BTC, ETH
from python import main as bot


def instrument_row(symbol):
    return {"symbol": symbol, "asset_class": "crypto", "instrument_type": "perp", "min_qty": "0.00001", "qty_increment": "0.00001", "price_increment": "0.01", "multiplier": "1", "status": "active", "tradable": True, "close_only": False, "shortable": True}


class Ledger(FakeAPI):
    def __init__(self):
        super().__init__()
        self.account = account()
        self.account["marked_at"] = bot.utc(NOW)
        self.positions = []
        self.fills = []
        self.events = []
        self.instrument_rows = [instrument_row(BTC), instrument_row(ETH)]
        self.private_reads = []
        self.failure: str | None = None
        self.bind = {"client_order_id": "mf1:" + "a" * 40, "seq": 1}

    def get(self, path):
        self.private_reads.append(path)
        if self.failure and self.failure in path:
            raise bot.APIError(503)
        parsed = urlsplit(path)
        if parsed.path == "/v1/account":
            return self.account.copy()
        if parsed.path == "/v1/positions":
            return {"as_of": bot.utc(NOW), "items": self.positions.copy()}
        if parsed.path == "/v1/fills":
            return {"items": self.fills.copy(), "has_more": False}
        if parsed.path.endswith("/events"):
            return {"items": self.events.copy(), "has_more": False}
        if parsed.path == "/v1/instruments":
            return {"items": self.instrument_rows.copy(), "has_more": False}
        if parsed.path.startswith("/v1/instruments/"):
            row = instrument_row(BTC)
            row.update(close_only=True, status="delisted", tradable=False)
            return row
        if parsed.path == "/v1/orders":
            query = parse_qs(parsed.query)
            if "client_order_id" in query:
                return {"items": [o for o in self.orders if o["client_order_id"] == query["client_order_id"][0]], "has_more": False}
            orders = [o for o in self.orders if o["status"] not in bot.TERMINAL] if query.get("status") == ["open"] else self.orders
            return {"items": [self.bind] + orders, "has_more": False}
        raise AssertionError("unexpected endpoint " + parsed.path)


class PublicFixture:
    def contexts(self):
        return {"BTC": {}, "ETH": {}}

    def quote(self, coin, context, now):
        return bot.Quote(bars(0.002)[-1].c, 0.0001, 0, now)

    def candles(self, coin, now):
        return bars(0.002)


class CycleTests(OfflineCase):
    @staticmethod
    def forbidden_market():
        class Forbidden(PublicFixture):
            def contexts(self):
                raise AssertionError("risk halt must bypass public market calls")
        return Forbidden()

    def make_engine(self, dry=False, existing=True):
        store = bot.Store(self.cfg.state_path)
        if existing:
            store.save(self.state)
        api = Ledger()
        engine = bot.Engine(replace(self.cfg, dry=dry), api, PublicFixture(), store)
        return engine, api

    def test_full_first_cycle_uses_history_and_ignores_bind(self):
        engine, api = self.make_engine(existing=False)
        engine.cycle(NOW)
        self.assertEqual(len(api.sent), 1)
        self.assertEqual(api.sent[0]["position_effect"], "open")
        self.assertEqual(api.sent[0]["asset_class"], "crypto")
        self.assertFalse(api.cancelled)
        self.assertEqual(engine.state["counter"], 1)

    def test_complete_dry_cycle_has_no_write_methods(self):
        engine, api = self.make_engine(dry=True)
        engine.cycle(NOW)
        self.assertFalse(api.sent)
        self.assertFalse(api.cancelled)
        self.assertIn('"event":"dry_order"', self.output.getvalue())

    def test_account_loss_is_saved_even_if_next_read_fails(self):
        engine, api = self.make_engine()
        api.account["equity"] = "9800"
        api.failure = "/v1/positions"
        with self.assertRaises(bot.APIError):
            engine.cycle(NOW)
        saved = engine.store.load()
        assert saved is not None
        self.assertTrue(saved["daily_halt"])
        self.assertEqual(saved["last_equity"], 9800)

    def test_fills_outage_does_not_block_daily_halt_close(self):
        engine, api = self.make_engine()
        api.account["equity"] = "9800"
        api.positions = [position()]
        api.failure = "/v1/fills"
        engine.market = self.forbidden_market()
        engine.cycle(NOW)
        self.assertEqual(len(api.sent), 1)
        self.assertEqual(api.sent[0]["position_effect"], "close")
        self.assertEqual(api.sent[0]["qty"], "5.000000000000001")

    def test_liquidation_event_flattens_and_latches(self):
        engine, api = self.make_engine()
        api.events = [{"revealed": True, "payload": {"type": "position.liquidated"}}]
        api.positions = [position()]
        engine.market = self.forbidden_market()
        engine.cycle(NOW)
        self.assertEqual(engine.state["halt"], "liquidation")
        self.assertEqual(api.sent[0]["position_effect"], "close")

    def test_at_cost_and_stale_marks_block_openings(self):
        for at_cost, marked_at in ((True, bot.utc(NOW)), (False, bot.utc(NOW - 600))):
            engine, api = self.make_engine()
            api.account.update(at_cost=at_cost, marked_at=marked_at)
            # Existing holding needs current marks to authorize another entry.
            p = position("0.5", bars(0.002)[-1].c)
            p["marked_at"] = marked_at
            api.positions = [p]
            engine.cycle(NOW)
            self.assertFalse(any(o["position_effect"] == "open" for o in api.sent))

    def test_missing_liquid_instrument_looked_up_for_exact_close(self):
        engine, api = self.make_engine()
        api.account["equity"] = "9800"
        api.positions = [position("-5.000000000000001")]
        api.instrument_rows = []
        engine.market = self.forbidden_market()
        engine.cycle(NOW)
        self.assertIn("/v1/instruments/BTC-PERP.HYPERLIQUID", api.private_reads)
        self.assertEqual(api.sent[0]["qty"], "5.000000000000001")
        self.assertEqual(api.sent[0]["side"], "buy")

    def test_used_account_without_state_refuses_initialization(self):
        engine, api = self.make_engine(existing=False)
        api.positions = [position()]
        with self.assertRaises(bot.SafetyError):
            engine.cycle(NOW)
        self.assertFalse(api.sent)

    def test_missing_state_cannot_reset_counter_after_zero_fill_order(self):
        engine, api = self.make_engine(existing=False)
        api.orders = [{"client_order_id": "mf1.abcdef12.19", "status": "cancelled", "filled_qty": "0"}]
        with self.assertRaises(bot.SafetyError):
            engine.cycle(NOW)
        self.assertIsNone(engine.state)
        self.assertFalse(api.sent)

    def test_pending_lookup_prevents_additional_cycle_order(self):
        engine, api = self.make_engine()
        engine.cycle(NOW)
        api.orders[0].update(status="filled", filled_qty=api.sent[0]["qty"])
        engine.cycle(NOW + 60)
        self.assertEqual(len(api.sent), 1)
        self.assertIsNone(engine.state["pending"])

    def test_foreign_open_order_halts_without_canceling_it_or_bind(self):
        engine, api = self.make_engine()
        api.orders = [{"client_order_id": "someone-else", "status": "accepted"}]
        engine.cycle(NOW)
        self.assertFalse(api.sent)
        self.assertFalse(api.cancelled)
        self.assertEqual(engine.state["halt"], "unjournaled_open_order")

    def test_unrevealed_liquidation_history_blocks_opening(self):
        engine, api = self.make_engine()
        api.events = [{"revealed": False}]
        engine.cycle(NOW)
        self.assertFalse(api.sent)

    def test_outside_window_does_not_even_read_account(self):
        engine, api = self.make_engine()
        engine.cycle(self.cfg.end)
        self.assertFalse(api.private_reads)

    def test_normal_entry_timeout_does_not_consume_participation_slot(self):
        engine, api = self.make_engine()
        api.error = bot.APIError()
        engine.cycle(NOW)
        self.assertEqual(engine.state["pending"]["reason"], "rebalance")
        self.assertFalse(engine.state["participation"])
        self.assertFalse(engine.state["sleeves"])
        api.error = None
        engine.cycle(NOW + 60)
        self.assertEqual(len(api.sent), 2)
        self.assertEqual(api.sent[0], api.sent[1])
        self.assertEqual(engine.state["counter"], 1)

    def test_stuck_pending_cancel_does_not_block_unrelated_hard_halt_exit(self):
        engine, api = self.make_engine()
        engine.submit(bot.Intent(BTC, "buy", "1", "open", 100, "rebalance"), NOW - 300)
        api.account["equity"] = "9600"
        api.positions = [position(symbol=ETH)]
        engine.market = self.forbidden_market()
        engine.cycle(NOW)
        self.assertIsNone(engine.state["pending"])
        self.assertEqual(len(engine.state["uncertain"]), 1)
        engine.cycle(NOW + 60)
        self.assertEqual(len(api.sent), 2)
        self.assertEqual(api.sent[-1]["symbol"], ETH)
        self.assertEqual(api.sent[-1]["position_effect"], "close")
        self.assertTrue(api.cancelled)

    def test_foreign_order_does_not_block_known_holding_risk_exit(self):
        engine, api = self.make_engine()
        api.account["equity"] = "9600"
        api.positions = [position()]
        api.orders = [{"client_order_id": "foreign", "status": "accepted"}]
        engine.market = self.forbidden_market()
        engine.cycle(NOW)
        self.assertEqual(api.sent[0]["position_effect"], "close")
        self.assertFalse(api.cancelled)

    def test_order_audit_outage_blocks_entries_not_stops(self):
        engine, api = self.make_engine()
        api.failure = "status=open"
        engine.cycle(NOW)
        self.assertFalse(api.sent)
        api.account["equity"] = "9600"
        api.positions = [position()]
        engine.market = self.forbidden_market()
        engine.cycle(NOW)
        self.assertEqual(api.sent[0]["position_effect"], "close")


class RevisionRegressionTests(OfflineCase):
    def test_replay_expires_during_slow_lookup(self):
        store = bot.Store(self.cfg.state_path)
        store.save(self.state)
        api = FakeAPI()
        engine = bot.Engine(self.cfg, api, None, store)
        api.error = bot.APIError()
        engine.submit(bot.Intent(BTC, "buy", "1", "open", 100, "rebalance"), NOW)
        engine.reconcile(NOW + 60, True, clock=lambda: NOW + 105, replay_deadline=NOW + 75)
        self.assertEqual(len(api.sent), 1)
        self.assertIsNotNone(engine.state["pending"])

    def test_stop_on_oversized_position_is_full_exit_not_resize(self):
        pos = position("20")
        self.quotes[BTC] = bot.Quote(94, 0.0001, 0, NOW)
        orders = self.plan({BTC: pos})
        order = next(o for o in orders if o.symbol == BTC)
        self.assertEqual(order.qty, "20")
        self.assertEqual(order.reason, "stop_loss")

    def test_exposure_limit_corrects_at_actual_cap(self):
        orders = self.plan({BTC: position("16")})
        order = next(o for o in orders if o.symbol == BTC)
        self.assertEqual(order.reason, "risk_resize")
        self.assertGreater(float(order.qty), 1)

    def test_participation_cap_does_not_mechanically_expand(self):
        self.state["sleeves"][BTC] = 0.025
        self.state["fills"] = [{"id": str(i), "at": bot.utc(NOW)} for i in range(12)]
        self.assertFalse(any(i.symbol == BTC for i in self.plan({BTC: position("2.5")})))

    def test_behind_schedule_trim_is_bounded_and_budget_limited(self):
        late = self.cfg.start + (self.cfg.end - self.cfg.start) * 0.4
        self.signals = {BTC: signal()}
        self.quotes = {s: replace(q, at=late) for s, q in self.quotes.items()}
        pos = position("7.2")
        pos["opened_at"] = bot.utc(late - 48 * bot.HOUR)
        order = next(o for o in self.plan({BTC: pos}, now=late) if o.symbol == BTC)
        self.assertEqual(order.reason, "participation_reduce")
        self.assertEqual(order.effect, "close")
        self.assertLessEqual(order.notional, 100)
        self.assertAlmostEqual(order.sleeve_weight, 0.062)
        self.state["turnover"][bot.utc(late)[:10]] = 7500
        self.assertFalse(any(i.symbol == BTC for i in self.plan({BTC: pos}, now=late)))

    def test_untransmitted_old_journal_can_retire_without_resetting_counter(self):
        store = bot.Store(self.cfg.state_path)
        store.save(self.state)
        api = FakeAPI()
        engine = bot.Engine(self.cfg, api, None, store)
        with patch.object(engine, "transmit"):
            engine.submit(bot.Intent(BTC, "buy", "1", "open", 100, "rebalance"), NOW)
        engine.reconcile(NOW + 600, False)
        self.assertEqual(engine.state["counter"], 1)
        self.assertIsNone(engine.state["pending"])
        self.assertFalse(engine.state["uncertain"])
        self.assertFalse(api.sent)

    def test_daily_baseline_preserves_overnight_loss(self):
        bot.risk_guards(self.state, 10000, NOW)
        _, scale = bot.risk_guards(self.state, 9800, NOW + 86400)
        self.assertEqual(scale, 0)
        self.assertTrue(self.state["daily_halt"])

    def test_corrupt_nested_journal_fails_closed(self):
        broken = {**self.state, "fills": [{"id": "bad", "at": "not-a-date"}]}
        bot.Store(self.cfg.state_path).save(broken)
        with self.assertRaises(bot.SafetyError):
            bot.Store(self.cfg.state_path).load()


class SandboxTests(OfflineCase):
    def run_copy(self, source, output):
        # Deliberately do not inherit ANY live environment (including credentials).
        return subprocess.run([sys.executable, "-B", str(bot.REPO / "main.py")], env={"MAKEFUN_BOT_DIR": str(source), "MAKEFUN_OUTPUT_DIR": str(output)}, capture_output=True, timeout=10)

    def test_copy_is_byte_identical_repeated_and_only_output(self):
        source = Path(self.temp.name) / "bot"
        source.mkdir()
        payload = b'{"test":"offline receipt fixture"}\r\n\x00\xff'
        (source / "PREDICTED.json").write_bytes(payload)
        for name in ("one", "two"):
            output = Path(self.temp.name) / name / "nested"
            result = self.run_copy(source, output)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(result.stderr, b"")
            self.assertEqual((output / "PREDICTED.json").read_bytes(), payload)
            self.assertEqual([p.name for p in output.iterdir()], ["PREDICTED.json"])

    def test_copy_missing_input_fails_without_other_artifacts(self):
        output = Path(self.temp.name) / "out"
        result = self.run_copy(Path(self.temp.name) / "missing", output)
        self.assertEqual(result.returncode, 1)
        self.assertFalse((output / "PREDICTED.json").exists())
        self.assertIn(b"Receipt copy failed", result.stderr)
