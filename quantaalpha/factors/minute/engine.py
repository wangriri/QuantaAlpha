from __future__ import annotations

import os
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterable, Mapping

import numpy as np
import pandas as pd

from quantaalpha.backtest.expression_utils import replace_data_column_tokens
from quantaalpha.factors.coder.expr_parser import parse_expression, parse_symbol
from quantaalpha.factors.coder import function_lib
from quantaalpha.log import logger

from . import operators
from .checkpoint import MinuteCheckpointStore
from .mongo_reader import MINUTE_COLUMNS, MinuteDataIssue, MongoMinuteProvider, is_sh_sz_a_share


MINUTE_FIELD_PATTERN = re.compile(r"\$m_(?:open|high|low|close|pre_close|volume|amount)\b")
FUNCTION_PATTERN = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")
MINUTE_COMMON_FUNCTIONS = {
    "ABS", "SIGN", "LOG", "EXP", "SQRT", "POW", "INV", "FLOOR",
    "MAX", "MIN", "GT", "LT", "GE", "LE", "EQ", "NE", "AND", "OR",
    "WHERE", "FILTER", "SEQUENCE",
}


def contains_minute_expression(expression: str) -> bool:
    return bool(MINUTE_FIELD_PATTERN.search(expression or "") or re.search(r"\bM_[A-Z0-9_]+\s*\(", expression or ""))


def _matching_parenthesis(text: str, opening: int) -> int:
    depth = 0
    for index in range(opening, len(text)):
        if text[index] == "(":
            depth += 1
        elif text[index] == ")":
            depth -= 1
            if depth == 0:
                return index
    raise ValueError(f"Unbalanced expression near: {text[opening:]}")


def _minute_reducer_calls(expression: str) -> list[str]:
    calls = []
    for match in FUNCTION_PATTERN.finditer(expression):
        if match.group(1) not in operators.DAILY_REDUCERS:
            continue
        opening = expression.find("(", match.start())
        end = _matching_parenthesis(expression, opening)
        calls.append(expression[match.start():end + 1])
    # Keep only outermost reducer strings. A reducer nested in another reducer is evaluated with it.
    return sorted({call for call in calls if not any(call != outer and call in outer for outer in calls)}, key=len, reverse=True)


@lru_cache(maxsize=1)
def _globals() -> dict:
    values = {"np": np, "pd": pd}
    for module in (function_lib, operators):
        for name in dir(module):
            value = getattr(module, name)
            if not name.startswith("_") and callable(value):
                values[name] = value
    values["__builtins__"] = {}
    return values


@lru_cache(maxsize=256)
def _compile_expression(expression: str, columns: tuple[str, ...]):
    parsed = parse_symbol(expression, columns)
    parsed = parse_expression(parsed)
    parsed = replace_data_column_tokens(parsed, columns)
    return compile(parsed, "<minute-expression>", "eval")


def _evaluate(expression: str, frame: pd.DataFrame):
    code = _compile_expression(expression, tuple(map(str, frame.columns)))
    return eval(code, _globals(), {"df": frame})


@dataclass
class MinuteExecutionReport:
    requested_stock_days: int = 0
    valid_stock_days: int = 0
    issues: list[MinuteDataIssue] | None = None
    issue_counts: Counter | None = None
    resumed_stocks: int = 0
    computed_stocks: int = 0
    checkpoint_path: str | None = None
    checkpoint_bytes: int = 0

    @property
    def coverage(self) -> float:
        return self.valid_stock_days / self.requested_stock_days if self.requested_stock_days else 0.0

    def to_dict(self) -> dict:
        reasons = self.issue_counts or Counter(issue.reason.split(":", 1)[0] for issue in (self.issues or []))
        return {
            "requested_stock_days": self.requested_stock_days,
            "valid_stock_days": self.valid_stock_days,
            "coverage": self.coverage,
            "issue_counts": dict(sorted(reasons.items())),
            "resumed_stocks": self.resumed_stocks,
            "computed_stocks": self.computed_stocks,
            "checkpoint_path": self.checkpoint_path,
            "checkpoint_bytes": self.checkpoint_bytes,
        }


class MinuteFactorEngine:
    """Two-stage executor: minute subexpressions first, then the existing daily expression."""

    def __init__(
        self,
        provider=None,
        max_workers: int | None = None,
        checkpoint_dir: str | os.PathLike | None = None,
        checkpoint_enabled: bool | None = None,
    ):
        self.provider = provider
        configured_workers = max_workers if max_workers is not None else os.environ.get("MINUTE_READ_WORKERS", "4")
        self.max_workers = max(1, min(int(configured_workers), 4))
        self.checkpoint_dir = checkpoint_dir
        self.checkpoint_enabled = (
            checkpoint_enabled
            if checkpoint_enabled is not None
            else (
                (provider is None or isinstance(provider, MongoMinuteProvider))
                and os.environ.get("MINUTE_CHECKPOINT_ENABLED", "1").lower() not in {"0", "false", "no"}
            )
        )
        self.last_report = MinuteExecutionReport(issues=[])

    def _provider(self):
        if self.provider is None:
            self.provider = MongoMinuteProvider()
        return self.provider

    @staticmethod
    def validate(expression: str, daily_columns: Iterable[str]) -> None:
        minute_fields = set(MINUTE_FIELD_PATTERN.findall(expression or ""))
        unknown_minute = minute_fields - set(MINUTE_COLUMNS)
        if unknown_minute:
            raise ValueError(f"Unknown minute fields: {sorted(unknown_minute)}")
        minute_functions = set(re.findall(r"\b(M_[A-Z0-9_]+)\s*\(", expression or ""))
        known_functions = {name for name in dir(operators) if name.startswith("M_") and callable(getattr(operators, name))}
        unknown_functions = minute_functions - known_functions
        if unknown_functions:
            raise ValueError(f"Unknown minute operators: {sorted(unknown_functions)}")
        reducers = _minute_reducer_calls(expression)
        if contains_minute_expression(expression) and not reducers:
            raise ValueError("Minute expression must end in M_TO_DAILY or an M_SESSION/M_FIRST/M_LAST reducer")
        for reducer in reducers:
            functions = set(FUNCTION_PATTERN.findall(reducer))
            daily_only = {name for name in functions if not name.startswith("M_") and name not in MINUTE_COMMON_FUNCTIONS}
            if daily_only:
                raise ValueError(f"Daily operators cannot run inside a minute branch: {sorted(daily_only)}")
        covered = expression
        for reducer in reducers:
            covered = covered.replace(reducer, "0")
        if MINUTE_FIELD_PATTERN.search(covered) or re.search(r"\bM_[A-Z0-9_]+\s*\(", covered):
            raise ValueError("Every minute branch must be reduced to one value per stock-day before daily operations")
        daily_fields = set(re.findall(r"\$[A-Za-z_][A-Za-z0-9_]*", covered))
        missing = daily_fields - set(map(str, daily_columns))
        if missing:
            raise KeyError(f"Missing daily fields: {sorted(missing)}")

    def calculate_many(self, expressions: Mapping[str, str], daily_frame: pd.DataFrame) -> pd.DataFrame:
        if not isinstance(daily_frame.index, pd.MultiIndex) or not {"datetime", "instrument"}.issubset(daily_frame.index.names):
            raise ValueError("daily_frame must use a (datetime, instrument) MultiIndex")
        minute_expressions = {name: expr for name, expr in expressions.items() if contains_minute_expression(expr)}
        if not minute_expressions:
            return pd.DataFrame({name: _as_daily_series(_evaluate(expr, daily_frame), daily_frame.index, name) for name, expr in expressions.items()})
        for expression in minute_expressions.values():
            self.validate(expression, daily_frame.columns)

        reducers_by_expression = {name: _minute_reducer_calls(expr) for name, expr in minute_expressions.items()}
        unique_reducers = list(dict.fromkeys(call for calls in reducers_by_expression.values() for call in calls))
        required_fields = sorted({field for call in unique_reducers for field in MINUTE_FIELD_PATTERN.findall(call)})
        temp_names = {call: f"$minute_result_{index}" for index, call in enumerate(unique_reducers)}
        dates = pd.DatetimeIndex(daily_frame.index.get_level_values("datetime").unique()).sort_values()
        minute_values = {name: [] for name in temp_names.values()}
        issues: list[MinuteDataIssue] = []
        requested = valid = 0
        resumed_stocks = computed_stocks = checkpoint_bytes = 0
        checkpoint_path = None

        provider = self._provider()
        if hasattr(provider, "iter_stock_days"):
            arrays = {name: np.full(len(daily_frame), np.nan, dtype=np.float64) for name in temp_names.values()}
            issue_counts: Counter = Counter()
            all_dates = daily_frame.index.get_level_values("datetime")
            jobs = []
            for instrument, positions in daily_frame.groupby(level="instrument", sort=False).indices.items():
                if is_sh_sz_a_share(instrument):
                    stock_dates = [pd.Timestamp(value).normalize() for value in all_dates.take(positions)]
                    jobs.append((str(instrument), positions, stock_dates))
                    requested += len(stock_dates)

            # Avoid duplicate first-use compilation when several worker threads
            # encounter the same reducer at the same time.
            minute_column_key = tuple(required_fields)
            for call in temp_names:
                _compile_expression(call, minute_column_key)

            def calculate_stock(job):
                instrument, positions, stock_dates = job
                date_offset = {date: offset for offset, date in enumerate(stock_dates)}
                frames = []
                stock_issues: Counter = Counter()
                for day in provider.iter_stock_days(instrument, stock_dates, required_fields):
                    for issue in day.issues:
                        stock_issues[issue.reason.split(":", 1)[0]] += 1
                    if not day.frame.empty:
                        frames.append(day.frame)
                if not frames:
                    empty_values = {
                        temp_name: np.full(len(stock_dates), np.nan, dtype=np.float64)
                        for temp_name in temp_names.values()
                    }
                    return instrument, positions, stock_dates, 0, stock_issues, empty_values

                # Keep only one stock's requested history in memory. Minute operators
                # already group by (date, instrument), so all valid days can be
                # evaluated in one vectorized call without crossing day boundaries.
                stock_frame = pd.concat(frames, copy=False)
                stock_index = stock_frame.index.droplevel("minute").unique()
                stock_values = {}
                for call, temp_name in temp_names.items():
                    value = _as_daily_series(_evaluate(call, stock_frame), stock_index, temp_name)
                    aligned = np.full(len(stock_dates), np.nan, dtype=np.float64)
                    for index, item in value.items():
                        aligned[date_offset[pd.Timestamp(index[0]).normalize()]] = float(item)
                    stock_values[temp_name] = aligned
                return instrument, positions, stock_dates, len(frames), stock_issues, stock_values

            workers = min(self.max_workers, len(jobs)) or 1
            checkpoint = None
            try:
                if self.checkpoint_enabled and jobs:
                    checkpoint = MinuteCheckpointStore(
                        reducers=unique_reducers,
                        dates=list(dates),
                        instruments=[job[0] for job in jobs],
                        row_count=len(daily_frame),
                        root=self.checkpoint_dir,
                    )
                    checkpoint_path = str(checkpoint.path)

                pending_jobs = []
                for instrument, positions, stock_dates in jobs:
                    saved = checkpoint.load(instrument, stock_dates) if checkpoint is not None else None
                    if saved is None or set(saved.values) != set(temp_names.values()):
                        pending_jobs.append((instrument, positions, stock_dates))
                        continue
                    valid += saved.valid_days
                    issue_counts.update(saved.issue_counts)
                    resumed_stocks += 1
                    for temp_name, values in saved.values.items():
                        arrays[temp_name][positions] = values

                if checkpoint is not None:
                    logger.info(
                        "Minute stock checkpoint: "
                        f"resumed {resumed_stocks}, pending {len(pending_jobs)}, "
                        f"total {len(jobs)}; path={checkpoint.path}"
                    )

                with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="minute-stock") as executor:
                    futures = [executor.submit(calculate_stock, job) for job in pending_jobs]
                    last_progress_log_at = time.monotonic()
                    for future in as_completed(futures):
                        instrument, positions, stock_dates, stock_valid, stock_issues, stock_values = future.result()
                        valid += stock_valid
                        issue_counts.update(stock_issues)
                        computed_stocks += 1
                        for temp_name, values in stock_values.items():
                            arrays[temp_name][positions] = values
                        if checkpoint is not None:
                            checkpoint.save(
                                instrument,
                                stock_dates,
                                stock_valid,
                                stock_issues,
                                stock_values,
                            )
                            now = time.monotonic()
                            if (
                                computed_stocks % 10 == 0
                                or now - last_progress_log_at >= 60
                                or computed_stocks == len(pending_jobs)
                            ):
                                logger.info(
                                    "Minute stock checkpoint progress: "
                                    f"{resumed_stocks + computed_stocks}/{len(jobs)} stocks"
                                )
                                last_progress_log_at = now
                if checkpoint is not None:
                    checkpoint.mark_complete()
                    checkpoint_bytes = checkpoint.size_bytes()
            finally:
                if checkpoint is not None:
                    checkpoint_bytes = max(checkpoint_bytes, checkpoint.size_bytes())
                    checkpoint.close()
            minute_values = {name: pd.Series(values, index=daily_frame.index) for name, values in arrays.items()}
        else:
            issue_counts = None
            for date in dates:
                date_slice = daily_frame.xs(date, level="datetime", drop_level=False)
                instruments = [item for item in date_slice.index.get_level_values("instrument").unique() if is_sh_sz_a_share(item)]
                requested += len(instruments)
                day = provider.load_day(date, instruments, required_fields)
                issues.extend(day.issues)
                if day.frame.empty:
                    continue
                valid += day.frame.index.droplevel("minute").unique().size
                for call, temp_name in temp_names.items():
                    value = _evaluate(call, day.frame)
                    value = _as_daily_series(value, day.frame.index.droplevel("minute").unique(), temp_name)
                    minute_values[temp_name].append(value)

        enriched = daily_frame.copy()
        for temp_name, parts in minute_values.items():
            combined = parts if isinstance(parts, pd.Series) else (pd.concat(parts).sort_index() if parts else pd.Series(dtype=float, name=temp_name))
            combined = combined[~combined.index.duplicated(keep="last")]
            enriched[temp_name] = combined.reindex(enriched.index)

        results = {}
        for name, expression in expressions.items():
            rewritten = expression
            for call, temp_name in temp_names.items():
                rewritten = rewritten.replace(call, temp_name)
            results[name] = _as_daily_series(_evaluate(rewritten, enriched), enriched.index, name)
        self.last_report = MinuteExecutionReport(
            requested,
            valid,
            issues,
            issue_counts,
            resumed_stocks,
            computed_stocks,
            checkpoint_path,
            checkpoint_bytes,
        )
        return pd.DataFrame(results, index=enriched.index)

    def calculate(self, name: str, expression: str, daily_frame: pd.DataFrame) -> pd.Series:
        return self.calculate_many({name: expression}, daily_frame)[name]


def _as_daily_series(value, index, name: str) -> pd.Series:
    if isinstance(value, pd.DataFrame):
        value = value.iloc[:, 0]
    if not isinstance(value, pd.Series):
        value = pd.Series(value, index=index)
    if "minute" in value.index.names:
        raise ValueError("Minute formula returned minute rows; add an explicit daily reducer")
    value = value.reindex(index)
    value.name = name
    return value.astype(np.float64)
