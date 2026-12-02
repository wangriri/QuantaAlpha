from __future__ import annotations

import unittest
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np
import pandas as pd

from quantaalpha.factors.minute.engine import MinuteFactorEngine, _compile_expression
from quantaalpha.factors.minute.checkpoint import MinuteCheckpointStore
from quantaalpha.factors.coder.expr_parser import parse_expression
from pymongo.errors import AutoReconnect
import yaml

from quantaalpha.factors.minute.mongo_reader import MongoMinuteProvider, MinuteDayResult, is_sh_sz_a_share, normalize_minute_documents
from quantaalpha.factors.minute.window_plan import (
    MinuteWindow,
    expected_bars_for_windows,
    infer_minute_window_plan,
)
from quantaalpha.factors.minute.quick_run import prepare_quick_run
from quantaalpha.factors.coder.factor import stage_minute_debug_hdf
from quantaalpha.evaluation.source_window import (
    is_same_day_minute_expression,
    minute_history_rows,
    minute_source_start,
)
from quantaalpha.factors.minute.operators import M_DELAY, M_SESSION_RETURN, M_SLICE


def minute_frame(date: str, instrument: str, closes: list[float]) -> pd.DataFrame:
    minutes = pd.date_range(f"{date} 09:30", periods=len(closes), freq="min")
    index = pd.MultiIndex.from_arrays(
        [[pd.Timestamp(date)] * len(minutes), [instrument] * len(minutes), minutes],
        names=["datetime", "instrument", "minute"],
    )
    return pd.DataFrame({"$m_close": closes, "$m_volume": np.arange(1, len(closes) + 1)}, index=index)


class FakeProvider:
    def __init__(self):
        self.calls = []

    def load_day(self, trade_date, instruments, minute_columns, minute_windows=None):
        self.calls.append((pd.Timestamp(trade_date), tuple(instruments), tuple(minute_columns), minute_windows))
        frames = []
        for offset, instrument in enumerate(instruments):
            base = 10 + offset + pd.Timestamp(trade_date).day
            frame = minute_frame(pd.Timestamp(trade_date).strftime("%Y-%m-%d"), instrument, [base, base + 1, base + 2])
            frames.append(frame[list(minute_columns)])
        return MinuteDayResult(pd.concat(frames).sort_index() if frames else pd.DataFrame(), [])


class FakeStreamingProvider:
    def __init__(self):
        self.calls = []

    def iter_stock_days(self, instrument, trade_dates, minute_columns, minute_windows=None):
        self.calls.append((instrument, len(trade_dates), minute_windows))
        for date in trade_dates:
            frame = minute_frame(pd.Timestamp(date).strftime("%Y-%m-%d"), instrument, [10, 11, 12])
            yield MinuteDayResult(frame[list(minute_columns)], [])


class MinuteOperatorTest(unittest.TestCase):
    def test_rolling_state_resets_each_stock_day(self):
        first = minute_frame("2024-01-02", "sz000001", [1, 2, 3])
        second = minute_frame("2024-01-03", "sz000001", [10, 11, 12])
        values = pd.concat([first, second])["$m_close"]
        delayed = M_DELAY(values)
        self.assertTrue(np.isnan(delayed.loc[(pd.Timestamp("2024-01-03"), "sz000001")].iloc[0]))

    def test_slice_and_session_return(self):
        values = minute_frame("2024-01-02", "sz000001", [10, 11, 12])["$m_close"]
        result = M_SESSION_RETURN(M_SLICE(values, 930, 932))
        self.assertAlmostEqual(result.iloc[0], 0.2)


class MinuteWindowPlanTest(unittest.TestCase):
    def test_tail_slice_is_inferred_dynamically(self):
        plan = infer_minute_window_plan([
            "M_SESSION_RETURN(M_SLICE($m_close, 1400, 1500))"
        ])
        self.assertEqual(plan.windows, (MinuteWindow(1400, 1500),))
        self.assertEqual(expected_bars_for_windows(plan.windows), 61)

    def test_multiple_formula_windows_are_merged(self):
        plan = infer_minute_window_plan([
            "M_SESSION_RETURN(M_SLICE($m_close, 930, 1000))",
            "M_SESSION_SUM(M_SLICE($m_volume, 1430, 1500))",
        ])
        self.assertEqual(
            plan.windows,
            (MinuteWindow(930, 1000), MinuteWindow(1430, 1500)),
        )

    def test_unsliced_or_unsafe_input_falls_back_to_full_day(self):
        self.assertTrue(infer_minute_window_plan(["M_SESSION_RETURN($m_close)"]).is_full_day)
        self.assertTrue(infer_minute_window_plan([
            "M_SESSION_RETURN(M_SLICE(M_TS_MEAN($m_close, 5), 1400, 1500))"
        ]).is_full_day)


class MinuteDataQualityTest(unittest.TestCase):
    def test_transient_mongo_cancellation_retries_the_read(self):
        class Collection:
            calls = 0

            def find(self, *_args):
                self.calls += 1
                if self.calls == 1:
                    raise AutoReconnect("operation cancelled")
                return [{"trade_time": "2025-01-02 09:30:00"}]

        collection = Collection()
        with patch("quantaalpha.factors.minute.mongo_reader.time.sleep"):
            rows = MongoMinuteProvider._read_rows(collection, {}, {})
        self.assertEqual(collection.calls, 2)
        self.assertEqual(len(rows), 1)

    def test_universe_accepts_only_shanghai_shenzhen_a_shares(self):
        self.assertTrue(is_sh_sz_a_share("sh600000"))
        self.assertTrue(is_sh_sz_a_share("sz300750"))
        self.assertFalse(is_sh_sz_a_share("bj430001"))
        self.assertFalse(is_sh_sz_a_share("sh000001"))  # index, not a stock
        self.assertFalse(is_sh_sz_a_share("sh900901"))  # B share

    def test_equivalent_timestamp_spellings_are_deduplicated(self):
        rows = []
        for minute, close in [("09:30:00", 10.0), ("09:31:00", 11.0), ("09:32:00", 12.0)]:
            rows.append({"trade_time": f"2024-09-25 {minute}", "close": close})
        rows.append({"trade_time": "2024-09-25T09:30:00Z", "close": 10.0 + 1e-7})
        result = normalize_minute_documents(rows, "2024-09-25", "sz300750", {"close"}, expected_bars=3)
        self.assertEqual(len(result.frame), 3)
        self.assertEqual(result.issues, [])

    def test_conflicting_duplicate_rejects_stock_day(self):
        rows = [
            {"trade_time": "2024-09-25 09:30:00", "close": 10.0},
            {"trade_time": "2024-09-25T09:30:00Z", "close": 10.5},
        ]
        result = normalize_minute_documents(rows, "2024-09-25", "sz300750", {"close"}, expected_bars=1)
        self.assertTrue(result.frame.empty)
        self.assertIn("conflicting_duplicate", result.issues[0].reason)

    def test_opening_pre_close_can_be_missing(self):
        rows = [
            {"trade_time": "2024-09-25 09:30:00", "close": 10.0, "pre_close": np.nan},
            {"trade_time": "2024-09-25 09:31:00", "close": 10.1, "pre_close": 10.1},
        ]
        result = normalize_minute_documents(
            rows, "2024-09-25", "sz300750", {"close", "pre_close"}, expected_bars=2
        )
        self.assertEqual(len(result.frame), 2)


class MinuteEngineTest(unittest.TestCase):
    def setUp(self):
        self.index = pd.MultiIndex.from_product(
            [pd.to_datetime(["2024-01-02", "2024-01-03"]), ["sh600000", "sz000001"]],
            names=["datetime", "instrument"],
        )
        self.daily = pd.DataFrame({"$pe_ttm": [10.0, 20.0, 12.0, 18.0]}, index=self.index)

    def test_minute_and_daily_stages_are_combined_and_days_are_loaded_once(self):
        provider = FakeProvider()
        engine = MinuteFactorEngine(provider)
        expressions = {
            "combined": "RANK(M_SESSION_RETURN(M_SLICE($m_close, 930, 932))) * RANK(1 / ($pe_ttm + 1e-8))",
            "volume": "RANK(M_SESSION_SUM($m_volume))",
        }
        result = engine.calculate_many(expressions, self.daily)
        self.assertEqual(result.shape, (4, 2))
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(set(provider.calls[0][2]), {"$m_close", "$m_volume"})
        self.assertEqual(engine.last_report.coverage, 1.0)

    def test_unreduced_minute_expression_is_rejected(self):
        engine = MinuteFactorEngine(FakeProvider())
        with self.assertRaisesRegex(ValueError, "must end"):
            engine.calculate("bad", "M_TS_MEAN($m_close, 5)", self.daily)

    def test_daily_operator_inside_minute_stage_is_rejected(self):
        engine = MinuteFactorEngine(FakeProvider())
        with self.assertRaisesRegex(ValueError, "Daily operators"):
            engine.calculate("bad", "M_TO_DAILY(TS_MEAN($m_close, 5))", self.daily)

    def test_beijing_instruments_are_not_requested(self):
        index = self.index.append(pd.MultiIndex.from_tuples(
            [(pd.Timestamp("2024-01-02"), "bj430001")], names=self.index.names
        ))
        daily = self.daily.reindex(index)
        provider = FakeProvider()
        MinuteFactorEngine(provider).calculate("x", "M_SESSION_MEAN($m_close)", daily)
        self.assertNotIn("bj430001", provider.calls[0][1])

    def test_streaming_provider_preserves_daily_output(self):
        provider = FakeStreamingProvider()
        result = MinuteFactorEngine(provider).calculate("x", "M_SESSION_RETURN($m_close) * $pe_ttm", self.daily)
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(result.notna().sum(), 4)
        self.assertAlmostEqual(result.iloc[0], 2.0)

    def test_streaming_formulas_are_compiled_once_for_all_stocks_and_days(self):
        _compile_expression.cache_clear()
        provider = FakeStreamingProvider()
        with patch("quantaalpha.factors.minute.engine.parse_expression", wraps=parse_expression) as parser:
            MinuteFactorEngine(provider, max_workers=2).calculate(
                "x", "M_SESSION_RETURN($m_close) * $pe_ttm", self.daily
            )
        # One compilation for the minute reducer and one for the rewritten daily expression.
        self.assertEqual(parser.call_count, 2)

    def test_streaming_stocks_use_bounded_parallel_workers(self):
        class ConcurrentProvider(FakeStreamingProvider):
            def __init__(self):
                super().__init__()
                self.active = 0
                self.max_active = 0
                self.lock = threading.Lock()

            def iter_stock_days(self, instrument, trade_dates, minute_columns, minute_windows=None):
                with self.lock:
                    self.active += 1
                    self.max_active = max(self.max_active, self.active)
                time.sleep(0.02)
                try:
                    yield from super().iter_stock_days(instrument, trade_dates, minute_columns, minute_windows)
                finally:
                    with self.lock:
                        self.active -= 1

        instruments = ["sh600000", "sh600036", "sz000001", "sz300750"]
        index = pd.MultiIndex.from_product(
            [pd.to_datetime(["2024-01-02", "2024-01-03"]), instruments],
            names=["datetime", "instrument"],
        )
        daily = pd.DataFrame({"$pe_ttm": np.arange(len(index)) + 1.0}, index=index)
        provider = ConcurrentProvider()
        result = MinuteFactorEngine(provider, max_workers=4).calculate(
            "x", "M_SESSION_RETURN($m_close) * $pe_ttm", daily
        )
        self.assertEqual(result.notna().sum(), len(index))
        self.assertEqual(provider.max_active, 4)

    def test_completed_stocks_resume_without_reading_mongo_again(self):
        with TemporaryDirectory() as folder:
            first_provider = FakeStreamingProvider()
            first_engine = MinuteFactorEngine(
                first_provider,
                max_workers=2,
                checkpoint_dir=folder,
                checkpoint_enabled=True,
            )
            first = first_engine.calculate(
                "x", "M_SESSION_RETURN($m_close) * $pe_ttm", self.daily
            )
            self.assertEqual(first_engine.last_report.computed_stocks, 2)
            self.assertEqual(first_engine.last_report.resumed_stocks, 0)

            resumed_provider = FakeStreamingProvider()
            resumed_engine = MinuteFactorEngine(
                resumed_provider,
                max_workers=2,
                checkpoint_dir=folder,
                checkpoint_enabled=True,
            )
            resumed = resumed_engine.calculate(
                "x", "M_SESSION_RETURN($m_close) * $pe_ttm", self.daily
            )
            pd.testing.assert_series_equal(first, resumed)
            self.assertEqual(resumed_provider.calls, [])
            self.assertEqual(resumed_engine.last_report.resumed_stocks, 2)
            self.assertEqual(resumed_engine.last_report.computed_stocks, 0)
            self.assertGreater(resumed_engine.last_report.checkpoint_bytes, 0)

    def test_checkpoint_reuses_and_remaps_reordered_reducers(self):
        dates = pd.to_datetime(["2024-01-02", "2024-01-03"])
        instruments = ["sh600000"]
        with TemporaryDirectory() as folder:
            first = MinuteCheckpointStore(
                reducers=["REDUCER_B", "REDUCER_A"],
                dates=dates,
                instruments=instruments,
                row_count=2,
                root=folder,
            )
            first.save(
                "sh600000",
                dates,
                valid_days=2,
                issue_counts={},
                values={
                    "$minute_result_0": np.array([10.0, 11.0]),  # REDUCER_B
                    "$minute_result_1": np.array([20.0, 21.0]),  # REDUCER_A
                },
            )
            first_path = first.path
            first.close()

            reordered = MinuteCheckpointStore(
                reducers=["REDUCER_A", "REDUCER_B"],
                dates=dates,
                instruments=instruments,
                row_count=2,
                root=folder,
            )
            saved = reordered.load("sh600000", dates)
            self.assertEqual(reordered.path, first_path)
            self.assertIsNotNone(saved)
            np.testing.assert_array_equal(saved.values["$minute_result_0"], [20.0, 21.0])
            np.testing.assert_array_equal(saved.values["$minute_result_1"], [10.0, 11.0])
            reordered.close()

    def test_failed_run_keeps_each_completed_stock_for_next_run(self):
        class FailingSecondStockProvider(FakeStreamingProvider):
            def iter_stock_days(self, instrument, trade_dates, minute_columns, minute_windows=None):
                if instrument == "sz000001":
                    self.calls.append((instrument, len(trade_dates), minute_windows))
                    raise RuntimeError("simulated interrupted read")
                yield from super().iter_stock_days(instrument, trade_dates, minute_columns, minute_windows)

        with TemporaryDirectory() as folder:
            interrupted_engine = MinuteFactorEngine(
                FailingSecondStockProvider(),
                max_workers=1,
                checkpoint_dir=folder,
                checkpoint_enabled=True,
            )
            with self.assertRaisesRegex(RuntimeError, "simulated interrupted read"):
                interrupted_engine.calculate(
                    "x", "M_SESSION_RETURN($m_close) * $pe_ttm", self.daily
                )

            resumed_provider = FakeStreamingProvider()
            resumed_engine = MinuteFactorEngine(
                resumed_provider,
                max_workers=1,
                checkpoint_dir=folder,
                checkpoint_enabled=True,
            )
            resumed = resumed_engine.calculate(
                "x", "M_SESSION_RETURN($m_close) * $pe_ttm", self.daily
            )

            self.assertEqual(resumed.notna().sum(), len(self.daily))
            self.assertEqual(resumed_provider.calls, [("sz000001", 2, None)])
            self.assertEqual(resumed_engine.last_report.resumed_stocks, 1)
            self.assertEqual(resumed_engine.last_report.computed_stocks, 1)

    def test_source_window_is_inferred_from_each_formula(self):
        simple = "RANK(M_SESSION_RETURN(M_SLICE($m_close,1430,1500))) * RANK($pe_ttm)"
        historical = "TS_MEAN(M_SESSION_RETURN($m_close),20) * RANK($pe_ttm)"
        self.assertTrue(is_same_day_minute_expression(simple))
        self.assertFalse(is_same_day_minute_expression(historical))
        self.assertEqual(minute_history_rows(simple), 0)
        self.assertEqual(minute_history_rows(historical), 19)
        self.assertEqual(minute_source_start(simple, "2023-01-01"), pd.Timestamp("2022-11-22"))
        self.assertEqual(minute_source_start(historical, "2023-01-01"), pd.Timestamp("2022-10-20"))

    def test_source_window_accumulates_nested_operators(self):
        expression = "TS_MEAN(TS_RANK(M_SESSION_RETURN($m_close),250),20)"
        self.assertEqual(minute_history_rows(expression), 268)
        self.assertEqual(minute_source_start(expression, "2023-01-01"), pd.Timestamp("2021-08-23"))

    def test_source_window_uses_longest_branch_in_combined_formulas(self):
        expression = (
            "TS_MEAN(M_SESSION_RETURN($m_close),20) + "
            "TS_ZSCORE(M_SESSION_RETURN($m_close),250)"
        )
        self.assertEqual(minute_history_rows(expression), 249)
        self.assertEqual(minute_source_start(expression, "2023-01-01"), pd.Timestamp("2021-09-24"))

    def test_recursive_or_unknown_operator_keeps_full_history_fallback(self):
        self.assertIsNone(minute_source_start("EMA(M_SESSION_RETURN($m_close),20)", "2023-01-01"))
        self.assertIsNone(minute_source_start("CUSTOM_TS(M_SESSION_RETURN($m_close),20)", "2023-01-01"))


class MinuteQuickRunTest(unittest.TestCase):
    def test_debug_subset_does_not_change_original_daily_hdf(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            dates = pd.bdate_range("2025-01-01", periods=70)
            index = pd.MultiIndex.from_product([dates, ["sz000001"]], names=["datetime", "instrument"])
            source = root / "source.h5"
            pd.DataFrame({"$pe_ttm": range(70)}, index=index).to_hdf(source, key="data")
            staged = root / "daily_pv.h5"
            staged.symlink_to(source)
            stage_minute_debug_hdf(staged)
            self.assertFalse(staged.is_symlink())
            self.assertEqual(len(pd.read_hdf(staged, key="data")), 60)
            self.assertEqual(len(pd.read_hdf(source, key="data")), 70)

    def test_daily_input_is_bounded_and_minute_bars_are_not_saved(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            dates = pd.bdate_range("2025-11-03", periods=24)
            index = pd.MultiIndex.from_product([dates, ["sz000001", "sh600000", "bj430001"]], names=["datetime", "instrument"])
            pd.DataFrame({"$pe_ttm": range(len(index))}, index=index).to_hdf(root / "debug.h5", key="data")
            config = {"periods": {}, "engine": {}}
            (root / "evaluation.yaml").write_text(yaml.safe_dump(config))
            source, evaluation, rows = prepare_quick_run(root / "debug.h5", root / "evaluation.yaml", root / "quick")
            result = pd.read_hdf(source, key="data")
            self.assertEqual(rows, 40)
            self.assertEqual(result.index.get_level_values("datetime").nunique(), 20)
            self.assertNotIn("bj430001", result.index.get_level_values("instrument"))
            self.assertEqual(sorted(path.name for path in source.parent.iterdir()), ["daily_pv.h5"])
            self.assertEqual(evaluation.parent, source.parent.parent)
            self.assertEqual(yaml.safe_load(evaluation.read_text())["periods"]["training"][0], dates[4].strftime("%Y-%m-%d"))


if __name__ == "__main__":
    unittest.main()
