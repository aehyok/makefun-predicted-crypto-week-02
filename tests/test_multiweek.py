"""Fixed-window EMA trend, flat participation and fair replay regressions."""
from dataclasses import asdict, replace
import math
from unittest.mock import Mock, patch

from python import main as bot
from tools import evaluate_public as evaluation
from test_harbor import OfflineCase, BTC, ETH, NOW, bars, signal, position, account, FakeAPI


class MultiweekSignalTests(OfflineCase):
    def test_named_ema_periods_use_deterministic_960_bar_warmup(self):
        self.assertEqual((bot.EMA_FAST, bot.EMA_SLOW), (120, 360))
        self.assertEqual((bot.HISTORY_WINDOW, bot.MIN_HISTORY), (960, 960))
        self.assertEqual(bot.ENTRY_SPREAD, 0.01)
        self.assertEqual(bot.REVERSAL_HYSTERESIS, 0.002)
        history = bot.validate_candles(bars(count=960), NOW)
        closes = [c.c for c in history]
        # A changed constant must reach the EMA call, not just its declaration.
        for fast, slow in ((120, 360), (121, 361)):
            with self.subTest(fast=fast, slow=slow):
                expected = bot.ema(closes, fast) / bot.ema(closes, slow) - 1
                with patch.multiple(bot, EMA_FAST=fast, EMA_SLOW=slow):
                    with patch.object(bot, "ema", wraps=bot.ema) as observed:
                        result = bot.compute_signal(history)
                    self.assertEqual([c.args for c in observed.call_args_list],
                                     [(closes, fast), (closes, slow)])
                    self.assertAlmostEqual(result.ema_spread, expected, places=14)
                    self.assertEqual(result.bar, history[-1].t)
                    self.assertEqual(result, bot.compute_signal(history))
        with self.assertRaisesRegex(bot.SafetyError, "signal_warmup_required"):
            bot.compute_signal(history[1:])

    def test_live_and_long_replay_have_identical_finite_seed(self):
        history = bars(0.0009, count=bot.HISTORY_WINDOW + 400)
        expected = bot.compute_signal(history[-bot.HISTORY_WINDOW:])
        self.assertEqual(asdict(bot.compute_signal(history)), asdict(expected))
        for i in range(400):
            history[i] = replace(history[i], c=1e100, h=1e100)
        self.assertEqual(asdict(bot.compute_signal(history)), asdict(expected))

    def test_full_window_is_required(self):
        with self.assertRaises(bot.SafetyError):
            bot.compute_signal(bars(count=bot.MIN_HISTORY - 1))

    def test_live_request_uses_same_window_as_signal(self):
        history = bars()
        raw = [{"t": c.t * 1000, **{k: str(getattr(c, k)) for k in ("o", "h", "l", "c", "v")}} for c in history]
        http = Mock()
        http.request.return_value = raw
        market = bot.Market(http)
        observed = market.candles("BTC", NOW)
        req = http.request.call_args.args[1]["req"]
        self.assertEqual(req["startTime"], (int(NOW // bot.HOUR) - bot.HISTORY_WINDOW) * bot.HOUR * 1000)
        self.assertEqual(len(observed), bot.HISTORY_WINDOW)
        self.assertEqual(asdict(bot.compute_signal(observed)), asdict(bot.compute_signal(history)))

    def test_entry_is_spread_threshold_not_mean_reversion(self):
        for drift, direction in ((0.0009, 1), (-0.0009, -1)):
            sig = bot.compute_signal(bars(drift))
            self.assertEqual(sig.direction, direction)
            self.assertTrue(sig.eligible)
            assert sig.ema_spread is not None
            self.assertGreaterEqual(abs(sig.ema_spread), bot.ENTRY_SPREAD)
        flat = bot.compute_signal(bars(0))
        self.assertFalse(flat.eligible)
        self.assertEqual(flat.direction, 0)

    def test_retains_direction_between_entry_threshold_and_cross(self):
        low_drift = bars(0.00002)
        cold = bot.compute_signal(low_drift)
        held = bot.compute_signal(low_drift, {"direction": 1, "regime": "trend"})
        assert held.ema_spread is not None
        self.assertGreater(held.ema_spread, 0)
        self.assertLess(held.ema_spread, bot.ENTRY_SPREAD)
        self.assertEqual(cold.direction, 0)
        self.assertEqual(held.direction, 1)
        self.assertFalse(held.eligible)

    def test_fixed_initial_stop_does_not_tighten_and_has_no_new_trail(self):
        sig = replace(bot.compute_signal(bars()), daily_vol=0.04)
        pos = position()
        bot.position_risk(self.state, BTC, pos, 100, sig, NOW)
        self.assertAlmostEqual(self.state["positions"][BTC]["stop"], 0.10)
        for price, vol in ((120, 0.01), (100, 0.08), (95, 0.01)):
            self.assertEqual(bot.position_risk(self.state, BTC, pos, price, replace(sig, daily_vol=vol), NOW + 60), "")
            self.assertAlmostEqual(self.state["positions"][BTC]["stop"], 0.10)
        self.assertEqual(bot.position_risk(self.state, BTC, pos, 89, sig, NOW + 120), "stop_loss")

    def test_ema_reversal_deadband_holds_then_closes_exactly_before_reopening(self):
        for side in (1, -1):
            with self.subTest(side=side):
                self.state = bot.fresh_state(self.cfg, account(), NOW)
                pos = position("5.000000000000001" if side > 0 else "-5.000000000000001")
                sig = signal(side, ema_spread=side * bot.ENTRY_SPREAD)
                bot.position_risk(self.state, BTC, pos, 100, sig, NOW)
                for signed_spread in (0, -0.0001):
                    self.signals = {BTC: replace(sig, ema_spread=side * signed_spread, direction=0, eligible=False)}
                    self.assertFalse(any(i.symbol == BTC for i in self.plan({BTC: pos})))
                self.signals = {BTC: replace(sig, ema_spread=-side * bot.REVERSAL_HYSTERESIS, direction=0, eligible=False)}
                orders = [i for i in self.plan({BTC: pos}) if i.symbol == BTC]
                self.assertEqual(len(orders), 1)
                order = orders[0]
                self.assertEqual(order.reason, "reversal_close")
                self.assertEqual(order.qty, pos["qty"].removeprefix("-"))
                self.assertEqual(order.side, "sell" if side > 0 else "buy")
                self.assertEqual(order.effect, "close")

    def test_fixed72_reversal_holds_inside_deadband_for_both_sides(self):
        for side in (1, -1):
            pos = position("5" if side > 0 else "-5")
            sig = signal(side, ema_spread=side * bot.ENTRY_SPREAD)
            state = bot.fresh_state(self.cfg, account(), NOW)
            bot.position_risk(state, BTC, pos, 100, sig, NOW)
            self.assertEqual(state["positions"][BTC]["stop_model"], "fixed72")
            for signed_spread in (0.0, -0.0001, -bot.REVERSAL_HYSTERESIS / 2,
                                  math.nextafter(-bot.REVERSAL_HYSTERESIS, 0.0)):
                with self.subTest(side=side, signed_spread=signed_spread):
                    crossed = replace(sig, ema_spread=side * signed_spread, direction=0, eligible=False)
                    self.assertEqual(bot.position_risk(state, BTC, pos, 100, crossed, NOW + 60), "")

    def test_fixed72_reversal_closes_at_and_beyond_deadband_for_both_sides(self):
        for side in (1, -1):
            for signed_spread in (-bot.REVERSAL_HYSTERESIS,
                                  math.nextafter(-bot.REVERSAL_HYSTERESIS, -math.inf), -0.01):
                with self.subTest(side=side, signed_spread=signed_spread):
                    state = bot.fresh_state(self.cfg, account(), NOW)
                    pos = position("5" if side > 0 else "-5")
                    sig = signal(0, ema_spread=side * signed_spread, eligible=False)
                    self.assertEqual(bot.position_risk(state, BTC, pos, 100, sig, NOW), "reversal_close")

    def test_fixed72_stop_loss_precedes_reversal_deadband_for_both_sides(self):
        for side in (1, -1):
            for signed_spread in (-bot.REVERSAL_HYSTERESIS / 2, -bot.REVERSAL_HYSTERESIS):
                with self.subTest(side=side, signed_spread=signed_spread):
                    state = bot.fresh_state(self.cfg, account(), NOW)
                    pos = position("5" if side > 0 else "-5")
                    sig = signal(side, ema_spread=side * signed_spread)
                    self.assertEqual(bot.position_risk(state, BTC, pos, 90 if side > 0 else 110, sig, NOW), "stop_loss")
                    self.assertEqual(state["cooldowns"][BTC], NOW + bot.STOP_COOLDOWN)

    def test_participation_sleeve_still_uses_timed_exit_not_ema_reversal(self):
        for side in (1, -1):
            with self.subTest(side=side):
                state = bot.fresh_state(self.cfg, account(), NOW)
                state["participation_positions"][BTC] = {"opened": NOW}
                pos = position("5" if side > 0 else "-5")
                sig = signal(side, ema_spread=-side * bot.REVERSAL_HYSTERESIS)
                self.assertEqual(bot.position_risk(state, BTC, pos, 100, sig, NOW), "")
                self.assertEqual(bot.position_risk(state, BTC, pos, 100, sig, NOW + 12 * bot.HOUR), "participation_exit")

    def test_first_observation_outage_uses_persisted_entry_signal(self):
        sig = replace(bot.compute_signal(bars()), daily_vol=0.04)
        self.state["signals"][BTC] = asdict(sig)
        pos = position()
        bot.position_risk(self.state, BTC, pos, 100, None, NOW)
        self.assertEqual(self.state["positions"][BTC]["stop_model"], "fixed72")
        self.assertAlmostEqual(self.state["positions"][BTC]["stop"], 0.10)
        bot.position_risk(self.state, BTC, pos, 100, replace(sig, daily_vol=0.01), NOW + 60)
        self.assertAlmostEqual(self.state["positions"][BTC]["stop"], 0.10)

    def test_qualified_trend_has_meaningful_independent_weight(self):
        sig = replace(bot.compute_signal(bars()), daily_vol=0.025)
        weights = bot.size_targets({BTC: sig}, self.quotes, enforce_portfolio=False)
        self.assertAlmostEqual(weights[BTC], 0.08)


class FlatParticipationTests(OfflineCase):
    def flat_setup(self):
        now = self.cfg.start + 0.4 * (self.cfg.end - self.cfg.start)
        now = math.floor(now / bot.HOUR) * bot.HOUR
        self.quotes = {s: replace(q, at=now) for s, q in self.quotes.items()}
        self.signals = {s: bot.compute_signal(bars(0, now=now)) for s in self.cfg.symbols}
        return now

    def test_flat_account_gets_bounded_secondary_trade(self):
        now = self.flat_setup()
        orders = self.plan(now=now)
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].reason, "participation")
        self.assertEqual(orders[0].effect, "open")
        self.assertLessEqual(orders[0].notional, 100)

    def test_fallback_never_overrides_halt_staleness_or_normal_trade(self):
        now = self.flat_setup()
        self.assertFalse(self.plan(scale=0, now=now))
        self.state["halt"] = "hard_drawdown"
        self.assertFalse(self.plan(now=now))
        self.state["halt"] = ""
        self.signals = {s: replace(sig, bar=sig.bar - bot.HOUR) for s, sig in self.signals.items()}
        self.assertFalse(self.plan(now=now))
        self.signals[BTC] = replace(bot.compute_signal(bars(now=now)), daily_vol=0.025)
        orders = self.plan(now=now)
        self.assertTrue(orders)
        self.assertTrue(all(i.reason == "rebalance" for i in orders))

    def test_fallback_spacing_and_timed_full_exit(self):
        now = self.flat_setup()
        self.state["last_participation_open"] = now - 11 * bot.HOUR
        self.assertFalse(self.plan(now=now))
        self.state["last_participation_open"] = now - 12 * bot.HOUR
        order = self.plan(now=now)[0]
        self.state["participation_positions"][order.symbol] = {"opened": now - 12 * bot.HOUR}
        pos = position(order.qty, symbol=order.symbol)
        exit_order = self.plan({order.symbol: pos}, now=now)[0]
        self.assertEqual(exit_order.reason, "participation_exit")
        self.assertEqual(exit_order.qty, order.qty)
        self.assertEqual(exit_order.effect, "close")

    def test_flat_participation_replay_keeps_same_id_and_spacing_journal(self):
        now = self.flat_setup()
        store = bot.Store(self.cfg.state_path)
        store.save(self.state)
        api = FakeAPI()
        api.error = bot.APIError()
        engine = bot.Engine(self.cfg, api, None, store)
        engine.submit(self.plan(now=now)[0], now)
        saved = store.load()
        assert saved is not None
        self.assertEqual(saved["last_participation_open"], now)
        self.assertTrue(saved["participation_positions"])
        body = api.sent[0]
        api.error = None
        engine.reconcile(now + 60, True)
        self.assertEqual(api.sent[-1], body)
        self.assertEqual(engine.state["counter"], 1)

    def test_calm_no_trend_week_can_reach_contest_minimum_safely(self):
        history = {s: bars(0, count=bot.HISTORY_WINDOW + 168) for s in self.cfg.symbols}
        report, trades = evaluation.simulate(history, hours=168)
        self.assertGreaterEqual(report["simulated_fills"], 10)
        self.assertTrue(any(t["reason"] == "participation" for t in trades))
        self.assertTrue(any(t["reason"] == "participation_exit" for t in trades))
        self.assertLessEqual(report["maximum_gross_fraction"], 0.011)
        self.assertFalse(report["hard_halt"])


class EvaluationTests(OfflineCase):
    def test_invalid_cost_stress_fails_closed(self):
        history = {BTC: bars(count=bot.HISTORY_WINDOW + 48)}
        for costs in (0, -1, float("nan"), float("inf")):
            with self.assertRaises(bot.SafetyError):
                evaluation.simulate(history, hours=48, cost_multiplier=costs)

    def test_invalid_persisted_stop_model_is_rejected(self):
        store = bot.Store(self.cfg.state_path)
        self.state["positions"][BTC] = {"side": 1, "entry": 100, "best": 100, "opened": NOW, "stop": 0.10, "stop_model": "unexpected"}
        store.save(self.state)
        with self.assertRaises(bot.SafetyError):
            store.load()

    def test_simulator_uses_bounded_past_and_charges_final_close(self):
        history = {BTC: bars(0.0009, count=bot.HISTORY_WINDOW + 48)}
        lengths = []
        actual = bot.compute_signal
        def record(rows, previous=None):
            lengths.append(len(rows))
            return actual(rows, previous)
        with patch.object(bot, "compute_signal", side_effect=record):
            report, trades = evaluation.simulate(history, hours=48)
        self.assertEqual(set(lengths), {bot.HISTORY_WINDOW})
        self.assertGreater(report["hypothetical_final_close_fills"], 0)
        booked = sum(t["notional"] * (bot.FEE + 0.0001 + 0.0002) for t in trades)
        self.assertGreater(report["fees_spread_slippage_dollars"], booked)

    def test_double_cost_is_applied_to_final_closes_too(self):
        history = {BTC: bars(0.0009, count=bot.HISTORY_WINDOW + 48)}
        one, _ = evaluation.simulate(history, hours=48)
        two, _ = evaluation.simulate(history, hours=48, cost_multiplier=2)
        self.assertLess(two["ending_equity_after_final_close_cost"], one["ending_equity_after_final_close_cost"])
        self.assertGreater(two["fees_spread_slippage_dollars"], one["fees_spread_slippage_dollars"])
