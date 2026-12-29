# Harbor Regime Crypto — fixed-window multi-week trend

## Focused change

The live strategy compares hourly **EMA 120 and EMA 360**, the **5-day / 15-day** trend pair, via the named constants `EMA_FAST` and `EMA_SLOW`. It enters independently per asset only when the relative EMA spread reaches **1%**, then holds until an opposing EMA spread reaches the **20 bps reversal exit deadband**, a frozen initial stop fires, or a portfolio safety exit intervenes. New mean-reversion entries are disabled. Round 3 adds only `REVERSAL_HYSTERESIS = 0.002` to the fixed72 EMA-spread reversal exit; the Round 2 EMA periods, 960-bar history/warmup, 1% entry threshold, sizing, risk guards, hard stops, safety checks and bind-order protections are unchanged. Historical results are mixed and do not establish profitability.

Scope remains standard-library Python 3.13, predicted.gg **paper crypto only**, with the existing `harbor-regime-crypto` binding. Race defaults are `2026-12-28T21:54:00Z <= now < 2027-01-04T21:54:00Z`. Entries stop one hour before the deadline; exact closes take priority in the last 15 minutes. No order is sent outside the race, and the resting `mf1:` bind order is never canceled.

## One consistent history window

Both live and simulated candidate signals use **exactly the last 960 completed one-hour candles**. The live request asks for that history; validation and `compute_signal` both enforce the finite window. Older prefixes cannot affect EMA seeds. At least 960 closed bars are required, including at startup; no forming bar or synthetic price history substitutes for them. Kraken remains history-only fallback plumbing, but its usual shorter OHLC response cannot satisfy this model's warmup, so an insufficient fallback fails closed.

Candles must be contiguous, unique and hourly aligned, with finite valid OHLCV, positive prices, reasonable hourly jumps and recent volume. The most recent closed candle must be the immediately previous UTC hour. Fresh Hyperliquid books/context marks/funding and fresh authenticated marks are still required for normal entries. Quote and account freshness are rechecked at the decision boundary and after any replay lookup. A missing quote alone never creates a holding exit; fresh venue marks may still justify independent stops. No cost-basis substitute invents a stop from stale data.

The default universe remains BTC, ETH, SOL, XRP, DOGE, AVAX and HYPE Hyperliquid perpetuals. Instrument minimum/increment, tradable, close-only and shortability checks are preserved. Explicit top-level shortability takes precedence; otherwise a verified matching-venue `copy_routes.shorting_supported` value is required. Every wire order is a crypto market/gtc quantity order with the exact supported fields.

## Signal, sizing and exits

Let `spread = EMA120 / EMA360 - 1`. A new long requires spread at least +1%; a new short requires at most -1%. A direction already observed persists while the spread retains its sign, but no addition is authorized below the entry threshold. For non-participation holdings with an EMA-spread signal, the fixed72 reversal exit requires `side * spread <= -REVERSAL_HYSTERESIS`, where `side` is +1 for a long and -1 for a short. `REVERSAL_HYSTERESIS = 0.002` is **20 bps**, one fifth of the unchanged **100 bps** `ENTRY_SPREAD = 0.01`: longs close at spread <= -0.002 and shorts at spread >= +0.002, including the boundary. Zero spread and smaller opposing moves do not by themselves close a holding, avoiding single-bar zero-cross whipsaws. This exit-only deadband does not change signal computation or entry eligibility and never suppresses hard stops or other safety exits. Participation sleeves retain their separate timed exits; legacy confirmation logic is unchanged. Reversals close first and can reopen only on a later fresh cycle with cooldowns satisfied.

Daily volatility uses the population standard deviation of the last **72 hourly log returns**, multiplied by `sqrt(24)`, with a 1% daily floor. Each qualified trend starts from `min(0.08, 0.002 / daily_vol)` of equity, reduced for shocks and adverse funding, then for drawdown tiers. Unlike the old model, a qualified trend does not receive a small ensemble-conviction multiplier. Candidate additions have **8% per-asset / 35% gross operating ceilings** and a **0.8% modeled daily portfolio-risk ceiling** under the retained conservative 0.75 correlation model. Long/short directions get no artificial hedge credit. This is a deliberate increase from the prior 0.4% portfolio-risk budget, still constrained by the unchanged loss guards.

Hard limits remain **15% per asset, 50% gross and 20% equity per opening/addition**. Additions are checked against actual holdings, cash reserve and buying power, not merely hypothetical target weights. Market movements can cross operating targets between polls; corrective reductions keep headroom below the hard ceilings. Quantities are rounded down by venue increments and rechecked after rounding. Full closes preserve the complete exact held decimal quantity.

A new model position freezes its initial stop distance at first observation: **2.5 × daily volatility**, bounded to **2.5%–15%** of asset price. Later volatility changes neither tighten nor widen that stop. New model holdings do not arm a trailing stop. Existing legacy journals retain their older stored stops/armed trails and legacy exits rather than silently widening old risk. No new range sleeve is created. Missing history cannot tighten a stored stop from a default estimate.

Shock and spread/funding gates remain conservative. Latest returns of three volatility units or more block entries; recent volatility shocks reduce or disable additions. The normal-entry benefit proxy is capped absolute EMA spread and must exceed three times estimated round-trip taker fees, spread and adverse funding. It is a heuristic, not a return forecast. Adverse funding reduces size; favorable funding never increases leverage.

## Preserved portfolio and execution safeguards

- Peak drawdown 1.5% halves risk; 2.5% quarters risk; 3.5% permanently halts and flattens. A rebound/restart does not clear a genuine halt.
- UTC daily loss of 1.2% latches a daily halt and flatten until the next UTC day. Rollover preserves observed overnight gaps rather than resetting away losses.
- Any liquidation fill/revealed liquidation event permanently halts new exposure. Hidden/unavailable liquidation history blocks entries.
- Risk exits, close-only restrictions and wind-down precede routine turnover/holding constraints. Stops retain eight-hour cooldowns. Unknown/foreign orders never authorize new risk.
- Normal holding adjustments keep wide deadbands, 24-hour holding rules, 12-hour routine spacing, a minimum notional, and the 75%-equity daily filled-turnover budget. Risk exits are not kept open merely to save fees.
- State stays outside the repository, behind an exclusive lock. Saves use a private temporary file, file fsync, atomic replace and directory fsync. Corrupt/mismatched state and missing state on a used account fail closed.
- Tags remain `mf1.<submitted_commit8>.<monotonic_counter>`. Counter and exact body are durable before POST. Uncertain retries reconcile/replay the same ID/body, with freshness and Retry-After handling. Partial fills remain pending until terminal confirmation.
- Aged uncertainty separately gates new risk until all original orders are confirmed terminal. Genuine daily/drawdown/liquidation halts are never cleared by reconciliation. Restart does not reset peaks, baselines, fills or counters.

## Participation even when initially flat

Normal strategy orders always have priority. Only if no normal order exists and the actual fill count is behind schedule after 20% of the race may the fallback run. It targets 12 actual fills as a safety margin over 10; no accepted-order count substitutes for fills.

Existing eligible holdings may still be trimmed in small bounded amounts. Additionally, an entirely flat account can open **one 1%-equity participation position**, scaled down by risk tiers, with **at least 12 hours between participation opening attempts globally** and at most one daily attempt per symbol. It closes after 12 hours (or earlier on a genuine risk exit). It is not expanded into a normal position. This is an explicit small eligibility-cost exception, not a claimed positive-edge trend trade.

This flat fallback still requires complete fresh history, a calm/no-jump signal, daily volatility no greater than 8%, a fresh book with spread at most 5 bps, acceptable funding, valid instrument/short permission, minimum quantity/notional, reserve/cap room, cooldowns and remaining turnover budget. Its direction follows the EMA sign; exactly neutral data uses a small long rather than fabricating a signal. No fallback bypasses a halt, uncertain order, race deadline or missing/stale data. Opening timestamps and sleeve lifecycles are journaled before sending, and ambiguous retries preserve the original spacing record.

An offline calm, no-trend, initially-flat weekly test reaches at least 10 hypothetical fills with no more than approximately 1% gross exposure. This demonstrates a bounded path, **not guaranteed venue fills**. Refusals, outages, halts, insufficient account size or a bot started too late can still prevent qualification. The mechanism knowingly incurs fees; cash-like participation alone cannot beat the score's cash floor.

## Round 3 out-of-sample evaluation motivation

The supplied Round 3 evaluation compares the **20 bps exit deadband** against the Round 2 **zero-cross exit**, with EMA 120/360 and all other rules fixed. It uses the 24-week hourly crypto history split into **16 training weeks**, an **8-week frozen out-of-sample holdout**, and **23 half-week-offset windows**, at **1x, 2x and 3x costs**, plus a continuous 24-week simulation. The reported mean weekly MPPM improves or ties in every split/cost combination while preserving **100% fill-10 participation** (16/16 train, 8/8 holdout, 23/23 offset at every cost level). These are supplied backtest results, not backtests rerun as part of this implementation.

| Split | Costs | Round 2 zero-cross MPPM | Round 3 deadband MPPM |
| --- | --- | ---: | ---: |
| Train, 16 | 1x | -0.0264 | -0.0101 |
| Train, 16 | 2x | -0.0773 | -0.0634 |
| Train, 16 | 3x | -0.1280 | -0.1142 |
| Frozen holdout, 8 | 1x | +0.2541 | +0.2562 |
| Frozen holdout, 8 | 2x | +0.2102 | +0.2102 |
| Frozen holdout, 8 | 3x | +0.1204 | +0.1204 |
| Half-week offsets, 23 | 1x | +0.1051 | +0.1113 |
| Half-week offsets, 23 | 2x | +0.0515 | +0.0585 |
| Half-week offsets, 23 | 3x | -0.0132 | -0.0069 |

In the supplied **continuous 24-week 1x** simulation, return improves from **+2.598% to +5.616%**, MPPM from **+0.0241 to +0.0831**, and turnover falls from **12.97 to 12.48**. The deadband wins 4/5 changed non-overlapping weeks and 5/6 changed offset weeks, with reported neighborhood stability across **0.002–0.008**. The small 0.002 deadband targets noisy exits rather than changing entry or exposure rules.

Training MPPM remains negative at every tested cost level, the holdout gain is small or tied, and offset windows overlap rather than supplying independent samples. The holdout has already been examined and is not a new untouched test for future tuning. These hypothetical results motivate a focused exit change; they do not establish future profitability, realistic venue execution or guaranteed fills.

## Round 2 out-of-sample evaluation motivation (historical)

The supplied Round 2 evaluation compared EMA 120/360 against the prior EMA 96/288 on the 24-week hourly history: **16 training weeks**, an **8-week frozen out-of-sample holdout**, and **23 half-week-offset windows**, with 1x, 2x and 3x cost stress. It reports improved mean weekly MPPM across every split and cost level and unchanged **100% fill-10 participation** (16/16 train, 8/8 holdout, 23/23 offset). Selected supplied results are recorded below; these backtests were not rerun as part of this code-only upgrade.

| Split | Costs | Prior EMA 96/288 MPPM | Round 2 EMA 120/360 MPPM |
| --- | --- | ---: | ---: |
| Train, 16 | 1x | -0.0609 | -0.0264 |
| Train, 16 | 2x | -0.1272 | -0.0773 |
| Frozen holdout, 8 | 1x | +0.2132 | +0.2541 |
| Frozen holdout, 8 | 2x | +0.0577 | +0.2102 |
| Frozen holdout, 8 | 3x | +0.0473 | +0.1204 |
| Half-week offsets, 23 | 1x | +0.0468 | +0.1051 |
| Half-week offsets, 23 | 2x | -0.0052 | +0.0515 |

Supplied 1x training mean/worst drawdown also improves from **1.46%/2.26%** to **1.39%/2.18%**. The change lengthens the trend horizon without weakening participation or risk constraints. Training MPPM remains negative, offset windows overlap and are not independent samples, and the already-examined holdout is not a new untouched test for future tuning. These hypothetical results motivate this focused upgrade; they do not establish future profitability or guarantee venue fills.

## Prior EMA 96/288 long-history evaluation (historical)

The results in this section, including the continuous runs and latest-week check, describe the **prior EMA 96/288 candidate** versus its older baseline, not the Round 2 EMA 120/360 strategy. They are retained as historical context.

Data is the supplied public Hyperliquid `candles-long.json`: seven assets with approximately 208 days of contiguous hourly data. Only completed rows are used. The first 960 common hours warm up the candidate. The remaining complete data supplies **24 disjoint 168-hour windows**, with fresh account/risk state in every window. The first **16 weeks** are training/selection; the last **8 weeks** are later holdout. Seven residual hours are excluded. Baseline signals use the same **480-hour** trailing input as their pre-change live feed, not all accumulated history; candidate signals use 960. The evaluator uses indexed trailing slices and a signal cache rather than rescanning all past candles each hour.

Only this entry's own `python/main.py` is read from the supplied pre-change archive. No other archive member is unpacked or used. The baseline was verified to match the repository before editing. Selection was predetermined: prefer the candidate if its training mean weekly MPPM exceeds baseline and at least 75% of training weeks have 10 in-loop fills. A training decision is written before holdout results. The candidate passed; parameters were not changed to optimize the holdout.

All results include end-of-run inventory closing costs. Base costs are 4.5 bps taker fee, 2 bps full spread, 2 bps extra slippage, and conservative 0.1 bp hourly funding charged for either direction. Double-cost stress doubles **all charged costs, including funding and final closes**; policy estimation gates remain unchanged, while resulting equity/loss guards can alter decisions. Signal and first-observed stop snapshots do not use future candles. Separate final inventory closes are not counted toward the reported in-loop fill gate.

| Independent weeks | Model / costs | Mean return/week | Mean weekly MPPM | Mean DD | Mean fills | Weeks with >=10 fills |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Train, 16 | Baseline 1x | -0.1655% | -0.08508 | 0.6996% | 40.31 | 16/16 |
| Train, 16 | Candidate 1x | -0.0527% | -0.06089 | 1.4587% | 19.38 | 16/16 |
| Train, 16 | Baseline 2x | -0.2512% | -0.12430 | 0.7507% | 40.31 | 16/16 |
| Train, 16 | Candidate 2x | -0.1976% | -0.12725 | 1.5100% | 20.06 | 16/16 |
| Holdout, 8 | Baseline 1x | +0.1897% | +0.06797 | 0.8033% | 36.63 | 8/8 |
| Holdout, 8 | Candidate 1x | +0.6810% | +0.21320 | 1.9763% | 30.38 | 8/8 |
| Holdout, 8 | Baseline 2x | +0.1279% | +0.03965 | 0.8304% | 36.63 | 8/8 |
| Holdout, 8 | Candidate 2x | +0.3310% | +0.05774 | 2.0198% | 30.25 | 8/8 |

The candidate improves mean training/holdout MPPM at base costs, but training remains negative. At doubled costs its training MPPM is slightly **worse** than baseline. Holdout candidate median weekly return is +0.1524% at base costs and +0.0596% doubled; only 4/8 holdout weeks have positive returns. Worst candidate weekly drawdown is 2.6914% at base costs and 2.7203% doubled.

Candidate mean weekly turnover is **higher**, not lower: 1.0447x versus baseline 0.9286x during training, and 1.2645x versus 0.6492x on holdout. Fewer fills carry larger exposure. Maximum observed candidate gross is 36.5871% and per-asset exposure 8.5566%, including drift, below the hard limits.

Continuous runs are also reported, without resetting a genuine halt mid-run:

| Continuous interval | Baseline 1x / 2x return | Candidate 1x / 2x return | Candidate 1x / 2x max DD |
| --- | ---: | ---: | ---: |
| Train: Jul 13 18:00–Nov 2 17:00 UTC, 2026 | -2.6782% / -3.0858% | -1.8136% / -2.4505% | 2.9621% / 3.1429% |
| Holdout: Nov 2 18:00–Dec 28 17:00 UTC, 2026 | +1.6236% / +1.3594% | +4.9781% / +2.4263% | 3.1959% / 3.3878% |

No sampled independent week or continuous run hit a permanent hard halt, but the doubled-cost continuous candidate drawdown approached 3.5%. These are hypothetical hourly close-to-close simulations, not live execution, a guarantee, or the sealed contest score. They omit historical L2, actual funding, intrahour stop paths, rejected/partial venue fills and realistic latency. Higher exposure materially raises variance. The held-out gain is promising only within this model; it does not establish a stable edge or future paid qualification.

The separate latest-week CLI check also ran at doubled costs, over **2026-12-22 01:00 to 2026-12-29 00:00 UTC**: **-1.8447% return**, **1.9800% maximum drawdown**, and **22 hypothetical in-loop fills**. This week is shifted seven hours later than the final nonoverlapping comparison window and is not an additional independent holdout. It is a losing recent sample despite the positive holdout average. Its exact reproduction command is:

```sh
python3.13 tools/evaluate_public.py \
  --candles-file /workspace/makefun/predicted/crypto-week-02/data/candles-long.json \
  --hours 168 --cost-multiplier 2 \
  --output-dir /home/box/.hermes/cache/scratch/harbor-multiweek/latest-week
```

## Reproduction and verification

From the repository root, with no key required:

```sh
env -u CT_API_KEY PYTHONDONTWRITEBYTECODE=1 python3.13 -m unittest discover -s tests -v
python3.13 -m py_compile main.py python/main.py
python3.13 tools/compare_trends.py \
  --candles-file /workspace/makefun/predicted/crypto-week-02/data/candles-long.json \
  --baseline-archive /workspace/makefun/predicted/crypto-week-02/baseline/repo-before.tar.gz \
  --output-dir /home/box/.hermes/cache/scratch/harbor-multiweek/evaluation
```

`training-decision.json` and `comparison.json` record the protocol, source/data hashes, per-week results and continuous runs. `tools/evaluate_public.py --candles-file ... --hours 168 --cost-multiplier 2 --output-dir ...` separately replays the latest available week. The old 480-hour dataset cannot warm up this 960-hour candidate.

The evaluator imports the current `python/main.py`; running these commands after Round 3 evaluates EMA 120/360 with the 20 bps reversal exit deadband and will not reproduce either the historical EMA 96/288 or Round 2 zero-cross numbers above. Unit tests verify the named constants, deterministic 960-bar warmup and long/short reversal boundaries, not the supplied out-of-sample performance claims.

Round 3 verification: all **121 offline tests passed**, including long/short holds at zero and inside the reversal deadband, exact-boundary and beyond-boundary reversal closes, exact-quantity close planning, stop-loss precedence, participation-sleeve timed exits and the two sandbox tests. Existing finite-window, sizing, drawdown, liquidation, restart, journaling and bind-order tests also pass. Compilation of `main.py` and `python/main.py` and `git diff --check` passed. The production-code diff is limited to the named hysteresis constant and reversal threshold; the root sandbox entrypoint and protected binding/license/README/owner files remain unchanged. No credentials, live account APIs, live orders, submissions, pushes or commits were used; changes are left unstaged on `main`.