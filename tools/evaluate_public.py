"""Public-only signal evaluation and deliberately simplified hourly simulation.

No key lookup, private API, PaperAPI construction, or Engine execution. Every
simulated fill and valuation is hypothetical, never claimed as venue execution.
"""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter
from dataclasses import asdict
import json
import math
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from python import main as bot


def simulate(histories, spread=0.0002, slippage=0.0002, funding_hourly=0.00001, *, hours=168, warmup=None, start_at=None, history_window=None, cost_multiplier=1.0, signal_cache=None):
    """At each closed-bar boundary, mark prior holdings, then fill new decisions.

    Uses the actual signal/sizing/planning/risk functions. Hypothetical market
    fills are immediate at the latest close plus fixed costs; real book depth,
    intrahour paths, historical funding and venue execution are NOT modeled.
    At most one trade per hour, intentionally slower than the live minute loop.
    """
    if not histories or not math.isfinite(cost_multiplier) or cost_multiplier <= 0:
        raise bot.SafetyError("invalid_evaluation_inputs")
    common = sorted(set.intersection(*({c.t for c in rows} for rows in histories.values())))
    warmup = getattr(bot, "MIN_HISTORY", 192) if warmup is None else warmup
    if len(common) < warmup + 24 or hours < 24:
        raise bot.SafetyError("not_enough_common_history_for_simulation")
    available = common[warmup:]
    if start_at is not None:
        available = [t for t in available if t + bot.HOUR >= start_at]
        times = available[:hours]
        if len(times) != hours:
            raise bot.SafetyError("requested_period_not_available")
    else:
        times = available[-min(hours, len(available)):]
    history_window = history_window or getattr(bot, "HISTORY_WINDOW", 480)
    first, last = times[0] + bot.HOUR, times[-1] + bot.HOUR
    cfg = bot.Config("00000000", Path.home() / ".local/state/harbor-evaluation-unused.json", symbols=tuple(histories), start=first, end=last + bot.HOUR)
    by_time = {s: {c.t: c for c in rows} for s, rows in histories.items()}
    row_times = {s: [c.t for c in rows] for s, rows in histories.items()}
    equity, peak, max_dd, total_fees, total_turnover = 10000.0, 10000.0, 0.0, 0.0, 0.0
    account = {"equity": "10000", "starting_cash": "10000", "cash": "10000", "buying_power": "50000", "agent_id": "hypothetical-only"}
    state = bot.fresh_state(cfg, account, first)
    instruments = {s: bot.Instrument(s, bot.Decimal("0.000001"), bot.Decimal("0.000001"), 1, True, False, True) for s in histories}
    quantities, previous_prices, opened = {}, {}, {}
    records, daily, reasons = [], {}, Counter()
    maximum_gross, maximum_asset = 0.0, 0.0
    for t in times:
        now = t + bot.HOUR
        prices = {s: by_time[s][t].c for s in histories}
        for s, qty in quantities.items():
            equity += qty * (prices[s] - previous_prices.get(s, prices[s]))
            equity -= abs(qty * prices[s]) * funding_hourly * cost_multiplier
        account.update(equity=str(equity), cash=str(equity), buying_power=str(equity * 5))
        dd, scale = bot.risk_guards(state, equity, now)
        sigs = {}
        for s, rows in histories.items():
            previous = state["signals"].get(s) or {}
            key = (id(bot), s, t, history_window, previous.get("regime"), previous.get("direction"))
            if signal_cache is not None and key in signal_cache:
                sigs[s] = signal_cache[key]
            else:
                end = bisect_right(row_times[s], t)
                past = rows[max(0, end - history_window):end]
                sigs[s] = bot.compute_signal(past, previous)
                if signal_cache is not None:
                    signal_cache[key] = sigs[s]
            state["signals"][s] = asdict(sigs[s])
        quotes = {s: bot.Quote(p, spread, funding_hourly, now) for s, p in prices.items()}
        positions = {s: {"qty": format(qty, ".12f"), "avg_cost": str(opened[s][1]), "mark_price": str(prices[s]), "marked_at": bot.utc(now), "opened_at": bot.utc(opened[s][0])} for s, qty in quantities.items() if abs(qty) > 1e-10}
        for s in list(state["positions"]):
            if s not in positions:
                del state["positions"][s]
                state["sleeves"].pop(s, None)
                state.get("participation_positions", {}).pop(s, None)
        intents = bot.plan_orders(cfg, state, account, positions, instruments, sigs, quotes, now, scale)
        if intents:
            intent = intents[0]
            symbol = intent.symbol
            signed = float(intent.qty) * (1 if intent.side == "buy" else -1)
            old = quantities.get(symbol, 0.0)
            if intent.effect == "close":
                signed = math.copysign(min(abs(signed), abs(old)), -old)
            costs = intent.notional * (bot.FEE + spread / 2 + slippage) * cost_multiplier
            equity -= costs
            total_fees += costs
            total_turnover += intent.notional
            new = old + signed
            if old == 0:
                opened[symbol] = (now, prices[symbol])
                state["positions"].pop(symbol, None)
                bot.position_risk(state, symbol, {"qty": str(new), "avg_cost": str(prices[symbol]), "opened_at": bot.utc(now)}, prices[symbol], sigs[symbol], now)
            elif intent.effect == "open":
                opened[symbol] = (opened[symbol][0], (abs(old) * opened[symbol][1] + abs(signed) * prices[symbol]) / abs(new))
            if abs(new) < 1e-9:
                quantities.pop(symbol, None)
            else:
                quantities[symbol] = new
            state["last_trade"][symbol] = now
            if intent.effect == "close":
                state["cooldowns"][symbol] = max(state["cooldowns"].get(symbol, 0), now + bot.COOLDOWN)
            if intent.reason in ("participation", "participation_reduce"):
                state["participation"][bot.utc(now)[:10] + ":" + symbol] = now
                state["sleeves"][symbol] = intent.notional / float(account["equity"]) if intent.effect == "open" else intent.sleeve_weight
                if intent.effect == "open":
                    state.setdefault("participation_positions", {})[symbol] = {"opened": now}
                    state["last_participation_open"] = now

            day = bot.utc(now)[:10]
            state["turnover"][day] = state["turnover"].get(day, 0) + intent.notional
            state["fills"].append({"id": str(len(records)), "at": bot.utc(now)})
            records.append({"at": bot.utc(now), **asdict(intent), "equity_after_costs": equity})
            reasons[intent.reason] += 1
        previous_prices = prices
        peak = max(peak, equity)
        max_dd = max(max_dd, 1 - equity / peak)
        maximum_gross = max(maximum_gross, sum(abs(q * prices[s]) for s, q in quantities.items()) / equity)
        maximum_asset = max([maximum_asset] + [abs(q * prices[s]) / equity for s, q in quantities.items()])
        daily[bot.utc(now)[:10]] = equity
    # Charge a hypothetical final liquidation of remaining inventory.
    end_close_notional = sum(abs(q * previous_prices[s]) for s, q in quantities.items())
    final_cost = end_close_notional * (bot.FEE + spread / 2 + slippage) * cost_multiplier
    equity -= final_cost
    total_fees += final_cost
    total_turnover += end_close_notional
    daily[bot.utc(last)[:10]] = equity
    day_equities = [10000.0, *daily.values()]
    if len(day_equities) > 1:
        day_equities[-1] = equity
    returns = [b / a - 1 for a, b in zip(day_equities, day_equities[1:])]
    mppm = 365 / -9 * math.log(sum((1 + r) ** -9 for r in returns) / len(returns)) if returns else 0.0
    return {
        "label": "HYPOTHETICAL hourly close-to-close sanity check, not execution evidence",
        "from": bot.utc(first), "to": bot.utc(last), "hours": len(times), "starting_equity": 10000,
        "ending_equity_after_final_close_cost": equity, "return_fraction": equity / 10000 - 1,
        "max_drawdown_fraction": max(max_dd, 1 - equity / peak), "simulated_fills": len(records),
        "hypothetical_final_close_fills": len(quantities), "participation_12_reached": len(records) >= 12,
        "turnover_times_initial_equity": total_turnover / 10000, "fees_spread_slippage_dollars": total_fees,
        "maximum_gross_fraction": maximum_gross, "maximum_asset_fraction": maximum_asset, "mppm_gamma10_approx": mppm,
        "reasons": dict(reasons), "daily_close_equities": daily, "hard_halt": state["halt"],
        "history_window": history_window, "cost_multiplier": cost_multiplier,
        "assumptions": {"taker_fee": bot.FEE, "spread": spread, "slippage_per_fill": slippage, "funding_hourly_cost_both_sides": funding_hourly},
        "limitations": ["No historical L2 or historical funding", "No intrahour stops or adverse gaps modeled", "Simulated instruments and immediate fills, not predicted.gg metadata or fills", "No optimization or out-of-sample validation; no profitability guarantee"],
    }, records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--candles-file", type=Path, help="Replay previously fetched public candles, without network")
    parser.add_argument("--coins", default=",".join(bot.DEFAULT_COINS))
    parser.add_argument("--hours", default=168, type=int, help="Requested simulation hours, capped by history after warmup")
    parser.add_argument("--cost-multiplier", default=1.0, type=float)
    args = parser.parse_args()
    out = args.output_dir.expanduser().resolve()
    if out == bot.REPO or bot.REPO in out.parents:
        parser.error("evaluation artifacts must be outside the repository")
    out.mkdir(parents=True, exist_ok=True)
    now = time.time()
    market = None if args.candles_file else bot.Market(bot.HTTP())
    history, reports, errors = {}, {}, {}
    if args.candles_file:
        raw = json.loads(args.candles_file.read_text())
        now = raw["as_of_epoch"]
        for s, rows in raw["candles"].items():
            candles = [bot.Candle(**c) for c in rows]
            # Retain complete input for historical replay; validate every row,
            # not just the strategy's finite trailing signal window.
            candles = [c for c in candles if c.t + bot.HOUR <= now]
            if any(b.t - a.t != bot.HOUR for a, b in zip(candles, candles[1:])):
                raise bot.SafetyError("gapped_or_duplicate_candles")
            for end in range(bot.HISTORY_WINDOW, len(candles) + bot.HISTORY_WINDOW, bot.HISTORY_WINDOW):
                stop = min(end, len(candles))
                chunk = candles[max(0, stop - bot.HISTORY_WINDOW):stop]
                if chunk:
                    bot.validate_candles(chunk, chunk[-1].t + bot.HOUR, minimum=1)
            history[s] = candles
    else:
        assert market is not None
        for coin in args.coins.split(","):
            symbol = coin.strip() + "-PERP.HYPERLIQUID"
            if not bot.SYMBOL_RE.fullmatch(symbol):
                parser.error("invalid coin")
            try:
                history[symbol] = market.candles(coin, now)
            except (bot.APIError, bot.SafetyError, ValueError, KeyError, TypeError) as error:
                errors[symbol] = type(error).__name__  # Never include a network body.
        (out / "candles.json").write_text(json.dumps({"as_of": bot.utc(now), "as_of_epoch": now, "source": "Hyperliquid candleSnapshot with Kraken OHLC fallback", "candles": {s: [asdict(c) for c in rows] for s, rows in history.items()}}, indent=2))
    for symbol, rows in history.items():
        reports[symbol] = {"bars": len(rows), "last_completed": bot.utc(rows[-1].t + bot.HOUR), "signal": asdict(bot.compute_signal(rows))}
    quotes = {}
    if not args.candles_file:
        assert market is not None
        try:
            contexts = market.contexts()
            for symbol in history:
                coin = symbol.split("-")[0]
                try:
                    quotes[symbol] = market.quote(coin, contexts[coin], time.time())
                except (bot.APIError, bot.SafetyError, KeyError, ValueError, TypeError, IndexError):
                    errors[symbol + ":quote"] = "unavailable"
        except (bot.APIError, bot.SafetyError, KeyError, ValueError, TypeError):
            errors["contexts"] = "unavailable"
    signals = {s: bot.compute_signal(rows) for s, rows in history.items()}
    weights = bot.size_targets(signals, quotes)
    report = {"as_of": bot.utc(now), "public_only": True, "private_api_called": False, "signals": reports, "public_quotes": {s: asdict(q) for s, q in quotes.items()}, "hypothetical_target_weights": weights, "errors": errors}
    if history:
        try:
            report["simulation"], records = simulate(history, hours=args.hours, cost_multiplier=args.cost_multiplier)
            (out / "simulated_trades.json").write_text(json.dumps(records, indent=2))
        except bot.SafetyError as error:
            report["simulation_error"] = str(error)
    (out / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False))
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if history and "simulation" in report else 1


if __name__ == "__main__":
    raise SystemExit(main())
