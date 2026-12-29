"""Regressions for real instrument shape and pre-launch behavior changes."""
from copy import deepcopy
from dataclasses import replace
import json
from unittest.mock import patch

from python import main as bot
from test_harbor import OfflineCase, FakeAPI, BTC, ETH, NOW, account, signal, position, bars
from test_integration import instrument_row, Ledger, PublicFixture


def live_row(symbol=BTC):
    row = instrument_row(symbol)
    row.pop("shortable")
    row["venue"] = "HYPERLIQUID"
    row["copy_routes"] = [{"display_name": "Hyperliquid", "platform": "hyperliquid", "route": "direct_api", "shorting_supported": True, "verified": True, "venue": "HYPERLIQUID"}]
    return row


class MetadataTests(OfflineCase):
    def test_full_dry_cycle_with_live_route_shape_logs_normal_short(self):
        class Bearish(PublicFixture):
            def quote(self, coin, context, now):
                return bot.Quote(bars(-0.002)[-1].c, 0.0001, 0, now)

            def candles(self, coin, now):
                return bars(-0.002)

        cfg = replace(self.cfg, symbols=(BTC,), dry=True)
        store = bot.Store(cfg.state_path)
        store.save(self.state)
        api = Ledger()
        api.instrument_rows = [live_row()]
        engine = bot.Engine(cfg, api, Bearish(), store)
        engine.cycle(NOW)
        orders = [json.loads(line) for line in self.output.getvalue().splitlines() if json.loads(line)["event"] == "dry_order"]
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["side"], "sell")
        self.assertEqual(orders[0]["reason"], "rebalance")
        self.assertGreater(orders[0]["notional"], 250)
        self.assertFalse(api.sent)
        self.assertFalse(api.cancelled)

    def test_live_copy_routes_shape_allows_qualified_short(self):
        row = live_row()
        parsed = bot.Instrument.parse(row)
        assert parsed is not None
        self.assertTrue(parsed.shortable)
        self.instruments[BTC] = parsed
        self.signals = {BTC: signal(-1)}
        orders = self.plan()
        self.assertTrue(orders)
        self.assertEqual(orders[0].side, "sell")
        self.assertEqual(orders[0].effect, "open")

    def test_explicit_top_level_shortable_overrides_routes(self):
        for explicit in (True, False, None):
            row = live_row()
            row["shortable"] = explicit
            parsed = bot.Instrument.parse(row)
            assert parsed is not None
            self.assertEqual(parsed.shortable, explicit is True)

    def test_unrelated_unverified_or_unsupported_route_cannot_enable_short(self):
        for changes in ({"venue": "OTHER"}, {"verified": False}, {"shorting_supported": False}):
            row = live_row()
            row["copy_routes"][0].update(changes)
            parsed = bot.Instrument.parse(row)
            assert parsed is not None
            self.assertFalse(parsed.shortable)

    def test_route_platform_matches_when_route_venue_is_absent(self):
        row = live_row()
        row["copy_routes"][0].pop("venue")
        parsed = bot.Instrument.parse(row)
        assert parsed is not None
        self.assertTrue(parsed.shortable)


class RecoveryTests(OfflineCase):
    def uncertain_engine(self):
        store = bot.Store(self.cfg.state_path)
        store.save(self.state)
        api = FakeAPI()
        api.error = bot.APIError()
        engine = bot.Engine(self.cfg, api, None, store)
        engine.submit(bot.Intent(BTC, "buy", "1", "open", 100, "rebalance"), NOW)
        engine.reconcile(NOW + 240, False)
        return engine, api

    def test_terminal_uncertainty_resumes_without_resetting_risk_or_counter(self):
        for terminal in sorted(bot.TERMINAL):
            with self.subTest(terminal=terminal):
                engine, api = self.uncertain_engine()
                self.assertEqual(bot.risk_guards(engine.state, 10000, NOW + 250)[1], 0)
                tag = next(iter(engine.state["uncertain"]))
                pending = engine.state["uncertain"][tag]
                api.orders = [{**pending["body"], "id": "offline-order", "status": terminal, "filled_qty": "0.4" if terminal in ("filled", "cancelled") else "0"}]
                before = {k: deepcopy(engine.state[k]) for k in ("counter", "peak", "day_equity", "fills", "turnover")}
                engine.reconcile_uncertain(NOW + 300)
                restarted = bot.Engine(self.cfg, api, None, engine.store)
                self.assertFalse(restarted.state["uncertain"])
                self.assertGreater(bot.risk_guards(restarted.state, 10000, NOW + 360)[1], 0)
                self.assertEqual({k: restarted.state[k] for k in before}, before)

    def test_recovery_does_not_clear_genuine_halts(self):
        for halt in ("hard_drawdown", "liquidation", "idempotency_conflict"):
            engine, api = self.uncertain_engine()
            engine.state["halt"] = halt
            p = next(iter(engine.state["uncertain"].values()))
            api.orders = [{**p["body"], "id": "offline-order", "status": "cancelled", "filled_qty": "0"}]
            engine.reconcile_uncertain(NOW + 300)
            self.assertEqual(bot.risk_guards(engine.state, 10000, NOW + 360)[1], 0)
            self.assertEqual(engine.state["halt"], halt)

    def test_hard_drawdown_observed_during_uncertainty_stays_latched(self):
        engine, api = self.uncertain_engine()
        bot.risk_guards(engine.state, 9600, NOW + 250)
        p = next(iter(engine.state["uncertain"].values()))
        api.orders = [{**p["body"], "id": "offline-order", "status": "filled", "filled_qty": "1"}]
        engine.reconcile_uncertain(NOW + 300)
        self.assertEqual(bot.risk_guards(engine.state, 11000, NOW + 86400)[1], 0)
        self.assertEqual(engine.state["halt"], "hard_drawdown")

    def test_legacy_uncertainty_marker_is_only_migrated_marker(self):
        self.state["halt"] = bot.LEGACY_UNCERTAIN_HALT
        self.assertGreater(bot.risk_guards(self.state, 10000, NOW)[1], 0)
        self.assertEqual(self.state["halt"], "")
        self.state["halt"] = bot.LEGACY_UNCERTAIN_HALT
        self.assertEqual(bot.risk_guards(self.state, 9600, NOW)[1], 0)
        self.assertEqual(self.state["halt"], "hard_drawdown")


class SlowStrategyTests(OfflineCase):
    def setUp(self):
        super().setUp()
        self.signals = {BTC: signal()}

    def test_normal_initial_entry_is_not_shrunk_to_participation(self):
        order = self.plan()[0]
        expected = bot.size_targets(self.signals, self.quotes, enforce_portfolio=False)[BTC] * 10000
        self.assertEqual(order.reason, "rebalance")
        self.assertGreater(order.notional, 250)
        self.assertAlmostEqual(order.notional, expected, delta=0.002)
        self.assertFalse(self.state["participation"])

    def test_normal_trade_wins_over_behind_schedule_participation(self):
        now = self.cfg.start + (self.cfg.end - self.cfg.start) * 0.5
        self.quotes = {s: replace(q, at=now) for s, q in self.quotes.items()}
        self.signals[ETH] = signal(-1)
        pos = position("7.2")
        pos["opened_at"] = bot.utc(now - 48 * bot.HOUR)
        orders = self.plan({BTC: pos}, now=now)
        self.assertTrue(any(i.symbol == ETH and i.reason == "rebalance" for i in orders))
        self.assertFalse(any(i.reason.startswith("participation") for i in orders))

    def test_raw_independent_weight_does_not_redistribute(self):
        one = bot.size_targets(self.signals, self.quotes, enforce_portfolio=False)
        two = bot.size_targets({BTC: signal(), ETH: signal(-1)}, self.quotes, enforce_portfolio=False)
        self.assertEqual(one[BTC], two[BTC])
        self.assertEqual(bot.size_targets(self.signals, self.quotes)[BTC], bot.size_targets({BTC: signal(), ETH: signal(-1)}, self.quotes)[BTC])

    def test_other_asset_signal_does_not_rebalance_incumbent(self):
        pos = position("7.2")
        pos["opened_at"] = bot.utc(NOW - 48 * bot.HOUR)
        self.assertFalse(any(i.symbol == BTC for i in self.plan({BTC: pos})))
        self.signals[ETH] = signal(-1)
        self.assertFalse(any(i.symbol == BTC for i in self.plan({BTC: pos})))

    def test_trend_holding_ignores_neutral_and_opposite_range_flicker(self):
        pos = position("7.2")
        pos["opened_at"] = bot.utc(NOW - 72 * bot.HOUR)
        bot.position_risk(self.state, BTC, pos, 100, signal(), NOW)
        for flicker in (signal(0, eligible=False, trend_score=0), signal(-1, regime="range", z=2), signal(1, strength=0.1, eligible=False)):
            self.signals[BTC] = flicker
            self.assertFalse(any(i.symbol == BTC for i in self.plan({BTC: pos})))

    def test_small_drift_in_operating_headroom_does_not_trim(self):
        pos = position("13.1")
        pos["opened_at"] = bot.utc(NOW - 48 * bot.HOUR)
        self.assertFalse(any(i.symbol == BTC for i in self.plan({BTC: pos})))

    def test_legacy_participation_cap_does_not_restrict_normal_sizing(self):
        self.state["sleeves"][BTC] = 0.025
        pos = position("2.5")
        pos["opened_at"] = bot.utc(NOW - 48 * bot.HOUR)
        order = next(i for i in self.plan({BTC: pos}) if i.symbol == BTC)
        self.assertEqual(order.effect, "open")
        self.assertEqual(order.reason, "rebalance")
        self.assertGreater(order.notional, 350)

    def test_missing_public_quote_does_not_close_healthy_holding(self):
        self.quotes = {}
        self.assertFalse(self.plan({BTC: position()}))

    def test_missing_quote_and_stale_mark_do_not_invent_stop(self):
        self.quotes = {}
        pos = position()
        pos.update(mark_price="50", marked_at=bot.utc(NOW - 600))
        self.assertFalse(self.plan({BTC: pos}))

    def test_fresh_venue_mark_can_still_trigger_stop_without_public_quote(self):
        self.quotes = {}
        pos = position()
        pos["mark_price"] = "94"
        order = self.plan({BTC: pos})[0]
        self.assertEqual(order.reason, "stop_loss")
        self.assertEqual(order.qty, pos["qty"])

    def test_missing_history_does_not_tighten_existing_stop(self):
        pos = position()
        bot.position_risk(self.state, BTC, pos, 100, signal(daily_vol=0.05), NOW)
        original = self.state["positions"][BTC]["stop"]
        self.assertEqual(bot.position_risk(self.state, BTC, pos, 96, None, NOW + 60), "")
        self.assertEqual(self.state["positions"][BTC]["stop"], original)

    def test_trailing_requires_gain_and_allows_broader_pullback(self):
        pos = position()
        self.assertEqual(bot.position_risk(self.state, BTC, pos, 101, signal(), NOW), "")
        self.assertFalse(self.state["positions"][BTC].get("trailing_active", False))
        self.assertEqual(bot.position_risk(self.state, BTC, pos, 98.2, signal(), NOW + 60), "")
        self.assertEqual(bot.position_risk(self.state, BTC, pos, 103, signal(), NOW + 120), "")
        self.assertTrue(self.state["positions"][BTC]["trailing_active"])
        self.assertEqual(bot.position_risk(self.state, BTC, pos, 100, signal(), NOW + 180), "")
        self.assertEqual(bot.position_risk(self.state, BTC, pos, 99.4, signal(daily_vol=0.08), NOW + 240), "trailing_stop")

    def test_short_trailing_uses_correct_direction(self):
        pos = position("-5")
        bot.position_risk(self.state, BTC, pos, 97, signal(-1), NOW)
        self.assertEqual(bot.position_risk(self.state, BTC, pos, 100.4, signal(-1), NOW + 60), "trailing_stop")

    def test_poll_repetition_and_missing_confirmation_bar_cannot_reverse(self):
        pos = position()
        opposite = signal(-1)
        for minute in range(60):
            self.assertEqual(bot.position_risk(self.state, BTC, pos, 100, opposite, NOW + minute * 60), "")
        skipped = replace(opposite, bar=opposite.bar + 4 * bot.HOUR)
        self.assertEqual(bot.position_risk(self.state, BTC, pos, 100, skipped, NOW + 4 * bot.HOUR), "")
        self.assertEqual(self.state["positions"][BTC]["opposite_since"], skipped.bar)

    def test_multi_day_trend_survives_noisy_short_window(self):
        history = bars(0.0009)
        sig = bot.compute_signal(history)
        self.assertEqual(sig.regime, "trend")
        self.assertEqual(sig.direction, 1)
        self.assertGreater(sig.trend_score, bot.ENTRY_SPREAD)

    def test_fallback_only_after_normal_planner_has_no_order(self):
        late = self.cfg.start + (self.cfg.end - self.cfg.start) * 0.4
        self.quotes = {s: replace(q, at=late) for s, q in self.quotes.items()}
        self.signals = {BTC: signal(strength=0.25)}
        initial = self.plan(now=late)[0]
        self.assertEqual(initial.reason, "rebalance")
        self.assertAlmostEqual(initial.notional, 200, delta=0.002)
        pos = position("2")
        pos["opened_at"] = bot.utc(late - 48 * bot.HOUR)
        order = self.plan({BTC: pos}, now=late)[0]
        self.assertEqual(order.reason, "participation_reduce")
        self.assertLessEqual(order.notional, 100)
        self.signals[ETH] = signal(-1)
        orders = self.plan({BTC: pos}, now=late)
        self.assertTrue(orders)
        self.assertTrue(all(i.reason == "rebalance" for i in orders))

    def test_actual_book_additions_respect_portfolio_risk_and_caps(self):
        self.signals = {BTC: signal(daily_vol=0.04), ETH: signal(-1, daily_vol=0.04)}
        pos = position("7.2")
        pos["opened_at"] = bot.utc(NOW - 48 * bot.HOUR)
        for order in self.plan({BTC: pos}):
            if order.effect == "open":
                weights = {BTC: 0.072, ETH: 0.0}
                weights[order.symbol] += (1 if order.side == "buy" else -1) * order.notional / 10000
                self.assertLessEqual(bot.portfolio_vol(weights, self.signals), bot.VOL_TARGET + 1e-10)
                self.assertLessEqual(sum(abs(w) for w in weights.values()), bot.GROSS_CAP)
                self.assertLessEqual(max(abs(w) for w in weights.values()), bot.ASSET_CAP)
                self.assertLessEqual(order.notional, 2000)


class FallbackRecoveryTests(OfflineCase):
    def test_same_fallback_attempt_replays_without_consuming_slot_twice(self):
        cfg = replace(self.cfg, symbols=(BTC,), start=NOW - 3 * 86400, end=NOW + 4 * 86400)
        store = bot.Store(cfg.state_path)
        store.save(bot.fresh_state(cfg, account(), NOW))
        api = Ledger()
        price = bars(0.002)[-1].c
        pos = position(format(200 / price, ".12f"), price)
        pos["opened_at"] = bot.utc(NOW - 48 * bot.HOUR)
        api.positions = [pos]
        api.error = bot.APIError()
        engine = bot.Engine(cfg, api, PublicFixture(), store)
        with patch.object(bot, "compute_signal", return_value=signal(strength=0.25)):
            engine.cycle(NOW)
            self.assertEqual(engine.state["pending"]["reason"], "participation_reduce")
            slots = deepcopy(engine.state["participation"])
            api.error = None
            engine.cycle(NOW + 60)
        self.assertEqual(len(api.sent), 2)
        self.assertEqual(api.sent[0], api.sent[1])
        self.assertEqual(engine.state["participation"], slots)
        self.assertEqual(engine.state["counter"], 1)
