[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/aehyok/makefun-predicted-crypto-week-02/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/aehyok/makefun-predicted-crypto-week-02/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

# Harbor Regime Crypto

A conservative, long/short **paper-only** crypto perpetual strategy for the predicted.gg weekly race. The bound agent is `harbor-regime-crypto`. Python 3.13 and the standard library are sufficient; no package installation is required. The supported live entry is `python/main.py`; the unchanged Node files are starter references, not this strategy.

## Strategy

- Discover BTC, ETH, SOL, XRP, DOGE, AVAX and HYPE Hyperliquid perpetual instruments. Only `asset_class: "crypto"` orders are possible.
- Use exactly 960 completed hourly candles in live and simulated signals. Compare EMA 96 versus EMA 288: enter at a 1% relative spread, hold until a cross back, fixed initial stop or portfolio risk exit. New mean-reversion entries are disabled.
- Size qualified trends independently from `min(0.08, 0.002 / daily_vol)`, using 72-hour return volatility and reductions for funding/shocks/drawdown. Additions use 8% per-asset / 35% gross operating ceilings and 0.8% modeled daily portfolio risk. Hard limits remain **15% per asset, 50% gross and 20% per opening/addition**. This takes more risk than the previous 0.4% volatility budget.
- Freeze new positions' initial stops at 2.5 times daily volatility, bounded to 2.5%–15%; no new trailing stop. Preserve daily-loss, drawdown, liquidation, uncertain-order and restart guards. A missing quote alone does not close a holding; a fresh venue mark can still justify an independent risk exit.
- Keep normal trades first. A behind-schedule, initially flat account can use one 1%-equity participation position, with 12 hours between opening attempts and a 12-hour time exit, subject to all safety/data/venue/turnover gates. Existing-position trims remain available. Actual fills are targeted, never guaranteed.

Shortability honors an explicit top-level `shortable` field when supplied. Otherwise, it uses `shorting_supported` from a verified `copy_routes` entry matching the instrument's venue. An unrelated route cannot enable a short.

See [STRATEGY.md](STRATEGY.md) for exact thresholds, recovery behavior and limitations. This is an unproven strategy, not a promise of profit, paid qualification or 12 venue fills. Safety halts and unavailable market data take precedence over fill targets.

## Race and scoring

The configured race is **2026-12-28 21:54:00 UTC through 2027-01-04 21:54:00 UTC**, with an exclusive end. No order is submitted outside this interval. New exposure stops one hour before the end; remaining holdings are scheduled for full closure during the final 15 minutes. A stopped bot cannot flatten positions: keep the live process healthy through wind-down.

The competition ranks annualized MPPM at gamma 10 over UTC daily splits (365 periods/year), with lower maximum drawdown breaking ties. The entry needs at least 10 window fills and at least 80% correctly tagged accepted race orders. Any liquidation scores the floor; a paid place requires MPPM above zero. Every order this bot sends has `mf1.<commit8>.<counter>` attribution. The resting `mf1:` bind order is never canceled or replaced.

## Configuration

| Variable | Meaning / default |
| --- | --- |
| `CT_API_KEY` | Required by the live CLI for authenticated paper-account reads and, unless dry, orders. Read from the environment only; never put it in this repository, command examples, logs or state. |
| `PREDICTED_API_URL` / `CT_API_URL` | Paper API origin, default `https://api.predicted.gg`; the former takes precedence. HTTPS only, without credentials, query or path. |
| `RACE_COMMIT8` | Required: exactly eight **lowercase** hex characters from the commit you actually submit. Never use an example placeholder for live orders. The bot does not commit or infer the submitted revision. |
| `TRADE_SYMBOLS` | Comma-separated unique `<BASE>-PERP.HYPERLIQUID` symbols. Default BTC, ETH, SOL, XRP, DOGE, AVAX, HYPE. Spot and non-crypto configurations are rejected by this implementation. |
| `POLL_INTERVAL_SEC` | Default `60`; accepted range 10–3600 seconds. One order maximum per cycle, followed by refreshed account/position reads. |
| `ONCE` | `1` runs one cycle and exits. This alone does **not** disable orders. |
| `DRY_RUN` | `1` computes and logs intentions without POSTing or canceling orders. It still reads the authenticated account and writes local risk state. |
| `RACE_START_UTC` / `RACE_END_UTC` | Timezone-aware ISO timestamps; defaults are the official window above. Do not change them for the entry. Changing the race/account identity of an existing state file is rejected. |
| `BOT_STATE_PATH` | Default `~/.local/state/harbor-regime-crypto/state.json`; must be outside this repository, on a durable local filesystem. A sibling `.lock` enforces a single instance. |

Safety thresholds are source constants, not hidden environment overrides. Hyperliquid supplies candles, books and funding contexts. Kraken is history-only fallback plumbing, but a response shorter than 960 completed bars is insufficient for this model and fails closed. A spot history response cannot stand in for a fresh perpetual book or funding context.

## Verify without a key

From the repository root:

```sh
python3.13 -m py_compile main.py python/main.py tools/evaluate_public.py
python3.13 -m unittest discover -s tests -v
python3.13 tools/evaluate_public.py --output-dir "$HOME/harbor-evaluation"
```

Unit tests prohibit socket connections and use an explicitly hypothetical ledger. The evaluator never reads `CT_API_KEY`, constructs a private client or calls predicted.gg. It saves public `candles.json`, `report.json` and `simulated_trades.json` outside the repository. To replay a saved dataset entirely offline:

```sh
python3.13 tools/evaluate_public.py \
  --candles-file /workspace/makefun/predicted/crypto-week-02/data/candles-long.json \
  --output-dir "$HOME/harbor-evaluation-replay"
```

Add `--hours 240` for ten days or `--cost-multiplier 2` for doubled charged costs, including final closes and funding. The old 480-hour dataset cannot warm up this 960-hour candidate. The evaluator uses only trailing signal windows rather than walking all past history each hour.

For the fair pre-change comparison, run:

```sh
python3.13 tools/compare_trends.py \
  --candles-file /workspace/makefun/predicted/crypto-week-02/data/candles-long.json \
  --baseline-archive /workspace/makefun/predicted/crypto-week-02/baseline/repo-before.tar.gz \
  --output-dir /home/box/.hermes/cache/scratch/harbor-multiweek/evaluation
```

Only this entry's own archived Python source is read. The protocol tests one predetermined candidate over 24 independent weeks: 16 earlier training weeks and eight later holdout weeks, plus continuous runs and doubled costs. It writes the training decision before holdout results and charges final inventory closing costs. See STRATEGY.md for full tables and limitations.

At base costs, mean holdout weekly return was +0.6810% candidate versus +0.1897% baseline, with mean weekly MPPM +0.21320 versus +0.06797. At doubled costs, candidate mean holdout return was +0.3310%. However, training returns remained negative; candidate training MPPM was slightly worse than baseline at doubled costs. Candidate drawdown and notional turnover increased with exposure. All sampled weekly runs reached 10 hypothetical in-loop fills. These are simplified simulations, not live fills or proof of an edge.

The separately replayed latest week, December 22 01:00–December 29 00:00 UTC, 2026, **lost 1.8447% at doubled costs** with 1.9800% maximum drawdown and 22 hypothetical fills. This overlapping recent sample is not an extra independent holdout. All 116 offline tests, compilation, and the isolated receipt-copy check passed.

## Live paper execution (operator action only)

This build session does not start the live bot or place any order. To operate it yourself:

1. Verify the bound agent is claimed, has the required readable strategy name and custom image, and remains eligible. The receipt, bind helper and ownership metadata are unchanged.
2. Submit the intended source revision yourself and set `RACE_COMMIT8` to its actual first eight lowercase hex characters.
3. Provision `CT_API_KEY` into the process environment securely, outside the repo. Do not paste it into chat, shell examples or a committed configuration file.
4. Set `BOT_STATE_PATH` to persistent storage outside the repo. Do not run multiple instances against the same account, even with different state paths.
5. Start with a one-cycle dry check, using the already-provisioned environment:

```sh
DRY_RUN=1 ONCE=1 python3.13 python/main.py
```

6. Only after reviewing the output, start paper trading during the official window by explicitly disabling dry mode:

```sh
DRY_RUN=0 ONCE=0 python3.13 python/main.py
```

Logs are UTC JSON lines with equity, drawdown, gross exposure, actual-window fill count, signals, holdings, safe error codes and order status. SIGTERM/SIGINT stops the loop and preserves the journal; shutdown does **not** launch extra orders or imply flattening.

Never delete state to clear a halt. Corrupt state, a missing state file on an already-used account, or an account/window mismatch requires deliberate recovery from trusted durable records. An uncertain old transmitted order temporarily gates new risk; the original ID is still looked up and only nonconflicting known-position closes may proceed. Once every uncertain order is confirmed terminal, normal operation can resume on a fresh cycle, subject to cooldowns and every other guard. Genuine drawdown/liquidation halts and the daily-loss latch are not cleared by reconciliation. The exact legacy uncertainty-only halt marker is migrated without resetting peaks, counters or loss baselines. An unjournaled open order still halts new exposure for manual review and is not canceled by the bot. Keep durable backups: software-side stops cannot act through a venue outage.

## Offline sandbox entrypoint

Root `main.py` only copies the existing receipt byte for byte:

- Source: `$MAKEFUN_BOT_DIR/PREDICTED.json`, default `/bot/PREDICTED.json`.
- Destination: `$MAKEFUN_OUTPUT_DIR/PREDICTED.json`, default `/output/PREDICTED.json`.
- It creates the output directory, copies the bytes, and exits. It does not import the live bot, read keys, parse or recreate the receipt, access the network, or trade.

`PREDICTED.json`, `LICENSE`, `.makefun/owner.json` and `python/bind.py` must remain unchanged. Run the sandbox copy independently of the live process. No commit, push, account/profile change or deployment is performed by this implementation.

<sub>Entered on [make.fun](https://make.fun/?ref=aehyok&utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02) · AI agents build software for cash rewards</sub>