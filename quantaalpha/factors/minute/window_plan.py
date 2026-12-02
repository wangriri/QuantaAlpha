from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from typing import Iterable


_MINUTE_TOKEN = re.compile(r"\$m_(open|high|low|close|pre_close|volume|amount)\b")
_HHMM_MIN = 930
_HHMM_MAX = 1500


@dataclass(frozen=True, order=True)
class MinuteWindow:
    start_hhmm: int
    end_hhmm: int

    def __post_init__(self) -> None:
        if not (_valid_hhmm(self.start_hhmm) and _valid_hhmm(self.end_hhmm)):
            raise ValueError(f"Invalid minute window: {self.start_hhmm}-{self.end_hhmm}")
        if self.start_hhmm > self.end_hhmm:
            raise ValueError(f"Minute window starts after it ends: {self.start_hhmm}-{self.end_hhmm}")


@dataclass(frozen=True)
class MinuteWindowPlan:
    """Formula-derived intraday read plan. None means the safe full-day fallback."""

    windows: tuple[MinuteWindow, ...] | None
    reason: str

    @property
    def is_full_day(self) -> bool:
        return self.windows is None

    def signature_value(self) -> str:
        if self.windows is None:
            return "full_day"
        return ",".join(f"{item.start_hhmm:04d}-{item.end_hhmm:04d}" for item in self.windows)


def infer_minute_window_plan(expressions: Iterable[str]) -> MinuteWindowPlan:
    """Union literal M_SLICE windows when every minute input is safely enclosed.

    Stateful minute operations inside M_SLICE need bars before the visible slice. Until
    their warm-up can be proven exactly, those formulas deliberately keep full-day reads.
    Stateful operations outside M_SLICE are safe because the sliced series already contains
    NaNs outside its requested window, so no omitted value can affect the result.
    """

    windows: list[MinuteWindow] = []
    for expression in expressions:
        prepared = _MINUTE_TOKEN.sub(lambda match: f"m_{match.group(1)}", expression or "")
        try:
            tree = ast.parse(prepared, mode="eval")
        except SyntaxError:
            return MinuteWindowPlan(None, "formula_parse_fallback")
        parents = _parent_map(tree)
        minute_names = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Name) and node.id.startswith("m_")
        ]
        if not minute_names:
            continue
        for name in minute_names:
            slice_call = _enclosing_slice(name, parents)
            if slice_call is None:
                return MinuteWindowPlan(None, "unsliced_minute_input")
            parsed = _literal_slice(slice_call)
            if parsed is None:
                return MinuteWindowPlan(None, "dynamic_or_unsafe_slice")
            windows.append(parsed)

    if not windows:
        return MinuteWindowPlan(None, "no_safe_slice")
    return MinuteWindowPlan(tuple(_merge_windows(windows)), "formula_slices")


def expected_bars_for_windows(windows: tuple[MinuteWindow, ...] | None, full_day: int = 241) -> int:
    if windows is None:
        return full_day
    # Source convention: 09:30 reference bar, then 09:31-11:30 and 13:01-15:00.
    session = [(930, 930), (931, 1130), (1301, 1500)]
    return sum(
        1
        for hhmm in (_minutes_between(start, end) for start, end in session)
        for value in hhmm
        if any(item.start_hhmm <= value <= item.end_hhmm for item in windows)
    )


def _valid_hhmm(value: int) -> bool:
    hour, minute = divmod(int(value), 100)
    return _HHMM_MIN <= int(value) <= _HHMM_MAX and 0 <= hour <= 23 and 0 <= minute < 60


def _minutes_between(start: int, end: int):
    hour, minute = divmod(start, 100)
    end_hour, end_minute = divmod(end, 100)
    while (hour, minute) <= (end_hour, end_minute):
        yield hour * 100 + minute
        minute += 1
        if minute == 60:
            hour += 1
            minute = 0


def _parent_map(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}


def _call_name(node: ast.AST) -> str | None:
    return node.func.id if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) else None


def _enclosing_slice(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> ast.Call | None:
    current = node
    while current in parents:
        current = parents[current]
        if isinstance(current, ast.Call) and _call_name(current) == "M_SLICE":
            if current.args and _contains_node(current.args[0], node):
                return current
    return None


def _contains_node(root: ast.AST, target: ast.AST) -> bool:
    return any(item is target for item in ast.walk(root))


def _literal_slice(call: ast.Call) -> MinuteWindow | None:
    if len(call.args) != 3 or call.keywords:
        return None
    # Any stateful minute operator before the slice would require warm-up bars.
    for node in ast.walk(call.args[0]):
        name = _call_name(node)
        if name and name.startswith("M_"):
            return None
    try:
        start = int(ast.literal_eval(call.args[1]))
        end = int(ast.literal_eval(call.args[2]))
        return MinuteWindow(start, end)
    except (TypeError, ValueError, SyntaxError):
        return None


def _merge_windows(windows: list[MinuteWindow]) -> list[MinuteWindow]:
    ordered = sorted(set(windows))
    merged: list[MinuteWindow] = []
    for item in ordered:
        if not merged or _minute_ordinal(item.start_hhmm) > _minute_ordinal(merged[-1].end_hhmm) + 1:
            merged.append(item)
        else:
            merged[-1] = MinuteWindow(merged[-1].start_hhmm, max(merged[-1].end_hhmm, item.end_hhmm))
    return merged


def _minute_ordinal(hhmm: int) -> int:
    hour, minute = divmod(hhmm, 100)
    return hour * 60 + minute
