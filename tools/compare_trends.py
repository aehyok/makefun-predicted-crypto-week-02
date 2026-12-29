"""Offline comparison of this entry's own archived baseline and current source.

One predetermined candidate only: EMA 96/288, 1% entry, 960-bar seed,
2.5x daily-volatility initial stop, 8% asset / 35% gross operating ceilings.
Selection uses the first two thirds of nonoverlapping weeks. The last third is
reported only after writing the training decision. No parameter search or API.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import statistics
import sys
import tarfile
import types

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from python import main as candidate
from tools import evaluate_public as evaluation


def load_data(path):
    raw = json.loads(path.read_text())
    histories = {}
    for symbol, series in raw["candles"].items():
        if not candidate.SYMBOL_RE.fullmatch(symbol):
            raise ValueError("invalid public symbol")
        rows = [candidate.Candle(**row) for row in series if row["t"] + 3600 <= raw["as_of_epoch"]]
        if len(rows) < 960 or any(b.t - a.t != 3600 for a, b in zip(rows, rows[1:])):
            raise ValueError("public history must be contiguous and sufficient")
        for end in range(960, len(rows) + 960, 960):
            stop = min(end, len(rows))
            part = rows[max(0, stop - 960):stop]
            candidate.validate_candles(part, part[-1].t + 3600, minimum=1)
        histories[symbol] = rows
    common = sorted(set.intersection(*({r.t for r in rows} for rows in histories.values())))
    if any(b - a != 3600 for a, b in zip(common, common[1:])):
        raise ValueError("common public history has gaps")
    return histories, common


def load_baseline(archive):
    # Explicitly whitelist the entry's own code. Never unpack the archive or
    # inspect credentials, receipts, owner metadata or any other file in it.
    with tarfile.open(archive, "r:gz") as tar:
        matches = [m for m in tar.getmembers() if m.name in ("./python/main.py", "python/main.py")]
        if len(matches) != 1 or not matches[0].isfile():
            raise ValueError("expected one own baseline python/main.py")
        stream = tar.extractfile(matches[0])
        assert stream is not None
        source = stream.read()
    module = types.ModuleType("harbor_archived_baseline")
    module.__file__ = str(candidate.REPO / "python/main.py")
    sys.modules[module.__name__] = module
    exec(compile(source, "own archived python/main.py", "exec"), module.__dict__)
    return module, hashlib.sha256(source).hexdigest()


def aggregate(reports):
    return {
        "windows": len(reports),
        "mean_mppm": statistics.mean(r["mppm_gamma10_approx"] for r in reports),
        "mean_return_pct": 100 * statistics.mean(r["return_fraction"] for r in reports),
        "median_return_pct": 100 * statistics.median(r["return_fraction"] for r in reports),
        "positive_windows": sum(r["return_fraction"] > 0 for r in reports),
        "fill_gate_windows": sum(r["simulated_fills"] >= 10 for r in reports),
        "mean_fills": statistics.mean(r["simulated_fills"] for r in reports),
        "mean_drawdown_pct": 100 * statistics.mean(r["max_drawdown_fraction"] for r in reports),
        "worst_drawdown_pct": 100 * max(r["max_drawdown_fraction"] for r in reports),
        "mean_turnover": statistics.mean(r["turnover_times_initial_equity"] for r in reports),
        "halted_windows": sum(bool(r["hard_halt"]) for r in reports),
        "maximum_gross_pct": 100 * max(r["maximum_gross_fraction"] for r in reports),
        "maximum_asset_pct": 100 * max(r["maximum_asset_fraction"] for r in reports),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candles-file", type=Path, required=True)
    parser.add_argument("--baseline-archive", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    out = args.output_dir.expanduser().resolve()
    if out == candidate.REPO or candidate.REPO in out.parents:
        parser.error("write comparison artifacts outside repository")
    out.mkdir(parents=True, exist_ok=True)
    histories, common = load_data(args.candles_file)
    baseline, baseline_hash = load_baseline(args.baseline_archive)
    available = common[960:]
    count = len(available) // 168
    if count < 6:
        parser.error("at least six complete independent weeks required")
    split = count * 2 // 3
    cache = {}
    result = {"protocol": __doc__, "baseline_sha256": baseline_hash,
              "candidate_sha256": hashlib.sha256((candidate.REPO / "python/main.py").read_bytes()).hexdigest(),
              "data_sha256": hashlib.sha256(args.candles_file.read_bytes()).hexdigest(),
              "common_bars": len(common), "warmup": 960,
              "train_weeks": split, "holdout_weeks": count - split,
              "ignored_tail_hours": len(available) - count * 168,
              "weekly": {}, "continuous": {}}
    implementations = {"baseline": (baseline, 480), "candidate": (candidate, 960)}
    for phase, indexes in (("train", range(split)), ("holdout", range(split, count))):
        phase_result = {}
        for costs in (1, 2):
            for label, (implementation, window) in implementations.items():
                evaluation.bot = implementation
                reports = []
                for week in indexes:
                    report, _ = evaluation.simulate(histories, hours=168, warmup=960,
                        start_at=available[week * 168] + 3600, history_window=window,
                        cost_multiplier=costs, signal_cache=cache)
                    reports.append(report)
                phase_result[f"{label}_{costs}x"] = {"summary": aggregate(reports), "windows": reports}
        result["weekly"][phase] = phase_result
        if phase == "train":
            a = phase_result["baseline_1x"]["summary"]
            b = phase_result["candidate_1x"]["summary"]
            result["training_decision"] = {
                "rule": "One candidate; prefer higher training mean weekly MPPM, with >=75% training weeks reaching 10 in-loop fills. No holdout-based retuning.",
                "preferred": "candidate" if b["mean_mppm"] > a["mean_mppm"] and b["fill_gate_windows"] >= 0.75 * b["windows"] else "baseline",
            }
            (out / "training-decision.json").write_text(json.dumps(result, indent=2))
            print(json.dumps({"phase": phase, "summaries": {k: v["summary"] for k, v in phase_result.items()}, "decision": result["training_decision"]}), flush=True)
        else:
            print(json.dumps({"phase": phase, "summaries": {k: v["summary"] for k, v in phase_result.items()}}), flush=True)
        for costs in (1, 2):
            for label, (implementation, window) in implementations.items():
                evaluation.bot = implementation
                start = indexes.start * 168
                report, _ = evaluation.simulate(histories, hours=len(indexes) * 168,
                    warmup=960, start_at=available[start] + 3600,
                    history_window=window, cost_multiplier=costs, signal_cache=cache)
                result["continuous"][f"{phase}_{label}_{costs}x"] = report
    evaluation.bot = candidate
    (out / "comparison.json").write_text(json.dumps(result, indent=2, allow_nan=False))
    print("Comparison:", out / "comparison.json", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
