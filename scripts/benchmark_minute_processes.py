#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import statistics
import time
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv
from pymongo import MongoClient

from quantaalpha.factors.minute.engine import MinuteFactorEngine


DEFAULT_FORMULA = "M_SESSION_RETURN(M_SLICE($m_close,1400,1500))"


def _ping_latency_ms(samples: int = 5) -> float:
    client = MongoClient(
        os.environ["MONGO_URI"], serverSelectionTimeoutMS=15000, connectTimeoutMS=15000
    )
    values = []
    try:
        for _ in range(samples):
            started = time.perf_counter()
            client.admin.command("ping")
            values.append((time.perf_counter() - started) * 1000)
    finally:
        client.close()
    return statistics.median(values)


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark minute-factor process counts read-only")
    parser.add_argument("--daily-hdf", default="data/results/minute_quick_verify/daily_pv.h5")
    parser.add_argument("--stocks", type=int, default=60)
    parser.add_argument("--days", type=int, default=20)
    parser.add_argument("--processes", default="1,2,4")
    parser.add_argument("--formula", default=DEFAULT_FORMULA)
    parser.add_argument("--output", default="data/results/minute_process_benchmark.json")
    args = parser.parse_args()

    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    if not os.environ.get("MONGO_URI"):
        raise RuntimeError("MONGO_URI is not configured")

    daily = pd.read_hdf(args.daily_hdf, key="data")
    dates = sorted(daily.index.get_level_values("datetime").unique())[-args.days:]
    instruments = sorted(daily.index.get_level_values("instrument").unique())[:args.stocks]
    selected = daily.loc[
        daily.index.get_level_values("datetime").isin(dates)
        & daily.index.get_level_values("instrument").isin(instruments)
    ].sort_index()

    results = []
    baseline = None
    for workers in [int(item) for item in args.processes.split(",") if item.strip()]:
        ping_before = _ping_latency_ms()
        engine = MinuteFactorEngine(
            process_workers=workers,
            max_workers=1,
            checkpoint_enabled=False,
        )
        started = time.monotonic()
        values = engine.calculate("benchmark", args.formula, selected)
        if baseline is None:
            baseline = values
        else:
            pd.testing.assert_series_equal(values, baseline)
        elapsed = time.monotonic() - started
        ping_after = _ping_latency_ms()
        report = engine.last_report.to_dict()
        results.append({
            "requested_processes": workers,
            "stocks": len(instruments),
            "days": len(dates),
            "rows": len(selected),
            "non_null_results": int(values.notna().sum()),
            "elapsed_seconds": elapsed,
            "stocks_per_minute": len(instruments) * 60.0 / elapsed,
            "mongo_ping_before_ms": ping_before,
            "mongo_ping_after_ms": ping_after,
            "mean_stock_read_seconds": report["mean_stock_read_seconds"],
            "window_plan": report["window_plan"],
            "matches_one_process": True,
        })
        print(json.dumps(results[-1], ensure_ascii=False), flush=True)

    payload = {
        "formula": args.formula,
        "daily_hdf": str(Path(args.daily_hdf).resolve()),
        "results": results,
    }
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    print(f"saved={output}")


if __name__ == "__main__":
    main()
