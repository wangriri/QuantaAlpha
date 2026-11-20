"""Conservative input-window inference for minute formulas."""

from __future__ import annotations

import math

import pandas as pd

from quantaalpha.factors.coder.factor_ast import (
    BinaryOpNode, ConditionalNode, FunctionNode, Node, NumberNode,
    UnaryOpNode, VarNode, parse_expression,
)
from quantaalpha.factors.minute.engine import contains_minute_expression


SAME_DAY_FUNCTIONS = {
    "RANK", "ZSCORE", "SCALE", "MEAN", "STD", "SKEW", "KURT", "MAX", "MIN", "MEDIAN",
    "ABS", "SIGN", "LOG", "EXP", "SQRT", "POW", "INV", "FLOOR",
    "GT", "LT", "GE", "LE", "EQ", "NE", "AND", "OR", "WHERE", "FILTER",
    "ADD", "SUBTRACT", "MULTIPLY", "DIVIDE", "SEQUENCE",
}


# function -> (window argument, default window, adjustment to preceding rows)
_ROLLING_FUNCTIONS: dict[str, tuple[int, int | None, int]] = {
    "TS_KURT": (1, 5, -1), "TS_SKEW": (1, 5, -1), "TS_RANK": (1, 5, -1),
    "TS_MAX": (1, 5, -1), "TS_MIN": (1, 5, -1), "TS_MEAN": (1, 5, -1),
    "TS_MEDIAN": (1, 5, -1), "TS_SUM": (1, 5, -1), "TS_ARGMAX": (1, 5, -1),
    "TS_ARGMIN": (1, 5, -1), "TS_STD": (1, 20, -1), "TS_VAR": (1, 5, -1),
    "WMA": (1, 20, -1), "COUNT": (1, 20, -1), "PROD": (1, 5, -1),
    "DECAYLINEAR": (1, 5, -1), "HIGHDAY": (1, 5, -1), "LOWDAY": (1, 5, -1),
    "SUMAC": (1, 10, -1), "TS_ZSCORE": (1, 5, -1), "TS_MAD": (1, 5, -1),
    "TS_QUANTILE": (1, 5, -1), "BB_MIDDLE": (1, None, -1),
    "BB_UPPER": (1, None, -1), "BB_LOWER": (1, None, -1),
    "TS_CORR": (2, 5, -1), "TS_COVARIANCE": (2, 5, -1),
    "REGBETA": (2, 5, -1), "REGRESI": (2, 5, -1), "SUMIF": (1, None, -1),
    "DELTA": (1, 1, 0), "DELAY": (1, 1, 0), "TS_PCTCHANGE": (1, 1, 0),
}

_UNBOUNDED_FUNCTIONS = {"EMA", "MACD", "RSI"}


def _literal_positive_int(node: Node | None) -> int | None:
    if not isinstance(node, NumberNode) or not float(node.value).is_integer():
        return None
    value = int(node.value)
    return value if value >= 0 else None


def _history_rows(node: Node) -> int | None:
    """Return preceding trading rows needed, or None when safety is unknown."""
    if isinstance(node, (VarNode, NumberNode)):
        return 0
    if isinstance(node, UnaryOpNode):
        return _history_rows(node.operand)
    if isinstance(node, BinaryOpNode):
        values = (_history_rows(node.left), _history_rows(node.right))
    elif isinstance(node, ConditionalNode):
        values = tuple(_history_rows(item) for item in (node.condition, node.true_expr, node.false_expr))
    elif isinstance(node, FunctionNode):
        raw_name = node.name.name if isinstance(node.name, VarNode) else node.name
        name = str(raw_name).upper()
        child_rows = tuple(_history_rows(arg) for arg in node.args)
        if any(value is None for value in child_rows):
            return None
        child_max = max(child_rows, default=0)
        if name.startswith("M_") or name in SAME_DAY_FUNCTIONS:
            return child_max
        if name in _UNBOUNDED_FUNCTIONS:
            return None
        if name == "SMA":
            if len(node.args) != 2:  # SMA(x, m, n) is recursive EWM.
                return None
            window = _literal_positive_int(node.args[1])
            return None if window is None else child_max + max(0, window - 1)
        if name == "PERCENTILE":
            if len(node.args) < 3:
                return child_max
            window = _literal_positive_int(node.args[2])
            return None if window is None else child_max + max(0, window - 1)
        spec = _ROLLING_FUNCTIONS.get(name)
        if spec is None:
            return None
        arg_index, default, adjustment = spec
        window = _literal_positive_int(node.args[arg_index]) if len(node.args) > arg_index else default
        if window is None:
            return None
        return child_max + max(0, window + adjustment)
    else:
        return None
    if any(value is None for value in values):
        return None
    return max(values, default=0)


def minute_history_rows(expression: str) -> int | None:
    """Infer required preceding daily rows for a minute formula."""
    if not contains_minute_expression(expression):
        return None
    try:
        return _history_rows(parse_expression(expression))
    except (AttributeError, TypeError, ValueError):
        return None


def is_same_day_minute_expression(expression: str) -> bool:
    return minute_history_rows(expression) == 0


def minute_source_start(expression: str, training_start: str) -> pd.Timestamp | None:
    history_rows = minute_history_rows(expression)
    if history_rows is None:
        return None
    # Conservative conversion covers weekends, exchange holidays and boundary
    # alignment without materialising a calendar or another cached data file.
    calendar_days = math.ceil(history_rows * 1.7) + 40
    return pd.Timestamp(training_start) - pd.Timedelta(days=calendar_days)
