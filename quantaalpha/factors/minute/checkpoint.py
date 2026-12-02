from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

import numpy as np
import pandas as pd


CHECKPOINT_FORMAT_VERSION = 2
DEFAULT_MAX_AGE_DAYS = 7
_TEMP_VALUE_PREFIX = "$minute_result_"


@dataclass(frozen=True)
class StockCheckpoint:
    valid_days: int
    issue_counts: dict[str, int]
    values: dict[str, np.ndarray]


def _dates_digest(dates: Sequence[pd.Timestamp]) -> str:
    values = np.asarray([pd.Timestamp(date).value for date in dates], dtype="<i8")
    return hashlib.sha256(values.tobytes()).hexdigest()


def _checkpoint_root(root: str | Path | None = None) -> Path:
    if root is not None:
        return Path(root).expanduser().resolve()
    configured = os.environ.get("MINUTE_CHECKPOINT_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parents[3] / "data" / "results" / "minute_checkpoints"


def _cleanup_expired(root: Path, max_age_days: int = DEFAULT_MAX_AGE_DAYS) -> None:
    cutoff = time.time() - max_age_days * 86400
    for path in root.glob("*.sqlite3*"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except FileNotFoundError:
            continue


def _normalized_payload(payload: Mapping[str, object]) -> dict[str, object]:
    normalized = dict(payload)
    normalized["reducers"] = sorted(str(item) for item in payload.get("reducers", []))
    return normalized


def _read_checkpoint_metadata(path: Path) -> tuple[str, dict[str, object], int] | None:
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            rows = dict(connection.execute("SELECT key, value FROM metadata"))
            stock_count = int(connection.execute("SELECT COUNT(*) FROM stocks").fetchone()[0])
        finally:
            connection.close()
        return str(rows.get("signature", "")), json.loads(rows["payload"]), stock_count
    except (json.JSONDecodeError, KeyError, sqlite3.Error, ValueError):
        return None


def _compatible_legacy_checkpoint(root: Path, payload: Mapping[str, object]) -> Path | None:
    expected = _normalized_payload(payload)
    candidates: list[tuple[int, float, Path]] = []
    for path in root.glob("*.sqlite3"):
        metadata = _read_checkpoint_metadata(path)
        if metadata is None or _normalized_payload(metadata[1]) != expected:
            continue
        candidates.append((metadata[2], path.stat().st_mtime, path))
    return max(candidates, default=None, key=lambda item: (item[0], item[1]))[2] if candidates else None


def _remap_temp_values(
    values: Mapping[str, np.ndarray],
    source_reducers: Sequence[str],
    target_reducers: Sequence[str],
) -> dict[str, np.ndarray]:
    if list(source_reducers) == list(target_reducers):
        return dict(values)
    target_index = {reducer: index for index, reducer in enumerate(target_reducers)}
    if set(source_reducers) != set(target_reducers) or len(target_index) != len(target_reducers):
        raise ValueError("Cannot remap incompatible minute checkpoint reducers")
    remapped: dict[str, np.ndarray] = {}
    for name, value in values.items():
        if not name.startswith(_TEMP_VALUE_PREFIX):
            remapped[name] = value
            continue
        source_index = int(name[len(_TEMP_VALUE_PREFIX):])
        reducer = source_reducers[source_index]
        remapped[f"{_TEMP_VALUE_PREFIX}{target_index[reducer]}"] = value
    return remapped


class MinuteCheckpointStore:
    """Durable per-stock minute results; never stores raw minute bars."""

    def __init__(
        self,
        reducers: Sequence[str],
        dates: Sequence[pd.Timestamp],
        instruments: Sequence[str],
        row_count: int,
        root: str | Path | None = None,
        execution_plan: str = "full_day",
    ):
        self.root = _checkpoint_root(root)
        self.root.mkdir(parents=True, exist_ok=True)
        _cleanup_expired(self.root)
        self.reducers = list(reducers)
        payload = {
            "version": CHECKPOINT_FORMAT_VERSION,
            "reducers": sorted(self.reducers),
            "dates": _dates_digest(dates),
            "instruments": hashlib.sha256("\n".join(sorted(instruments)).encode()).hexdigest(),
            "row_count": int(row_count),
            "execution_plan": str(execution_plan),
        }
        self.signature = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
        canonical_path = self.root / f"{self.signature[:24]}.sqlite3"
        self.path = canonical_path if canonical_path.exists() else (_compatible_legacy_checkpoint(self.root, payload) or canonical_path)
        self.connection = sqlite3.connect(self.path)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=NORMAL")
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS stocks (
                instrument TEXT PRIMARY KEY,
                dates_digest TEXT NOT NULL,
                valid_days INTEGER NOT NULL,
                issue_counts TEXT NOT NULL,
                values_blob BLOB NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        existing = self.connection.execute(
            "SELECT value FROM metadata WHERE key='signature'"
        ).fetchone()
        stored_payload_row = self.connection.execute(
            "SELECT value FROM metadata WHERE key='payload'"
        ).fetchone()
        if stored_payload_row is not None:
            stored_payload = json.loads(stored_payload_row[0])
            if _normalized_payload(stored_payload) != _normalized_payload(payload):
                raise RuntimeError(f"Minute checkpoint signature mismatch: {self.path}")
            self.storage_reducers = [str(item) for item in stored_payload.get("reducers", [])]
        else:
            self.storage_reducers = list(payload["reducers"])
            self.connection.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES('payload', ?)",
                (json.dumps(payload, ensure_ascii=False, sort_keys=True),),
            )
        if existing is None:
            self.connection.execute(
                "INSERT INTO metadata(key, value) VALUES('signature', ?)",
                (self.signature,),
            )
        self.connection.commit()

    def load(self, instrument: str, dates: Sequence[pd.Timestamp]) -> StockCheckpoint | None:
        row = self.connection.execute(
            "SELECT dates_digest, valid_days, issue_counts, values_blob FROM stocks WHERE instrument=?",
            (instrument,),
        ).fetchone()
        if row is None or row[0] != _dates_digest(dates):
            return None
        with np.load(io.BytesIO(row[3]), allow_pickle=False) as archive:
            values = {name: archive[name].astype(np.float64, copy=False) for name in archive.files}
        values = _remap_temp_values(values, self.storage_reducers, self.reducers)
        if any(len(value) != len(dates) for value in values.values()):
            return None
        return StockCheckpoint(
            valid_days=int(row[1]),
            issue_counts={str(k): int(v) for k, v in json.loads(row[2]).items()},
            values=values,
        )

    def save(
        self,
        instrument: str,
        dates: Sequence[pd.Timestamp],
        valid_days: int,
        issue_counts: Mapping[str, int],
        values: Mapping[str, np.ndarray],
    ) -> None:
        storage_values = _remap_temp_values(values, self.reducers, self.storage_reducers)
        buffer = io.BytesIO()
        np.savez_compressed(
            buffer,
            **{name: np.asarray(value, dtype=np.float64) for name, value in storage_values.items()},
        )
        self.connection.execute(
            """
            INSERT OR REPLACE INTO stocks(
                instrument, dates_digest, valid_days, issue_counts, values_blob, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                instrument,
                _dates_digest(dates),
                int(valid_days),
                json.dumps(dict(issue_counts), sort_keys=True),
                sqlite3.Binary(buffer.getvalue()),
                time.time(),
            ),
        )
        self.connection.commit()

    def mark_complete(self) -> None:
        self.connection.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES('complete', 'true')"
        )
        self.connection.commit()

    def size_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(f"{self.path}{suffix}")
            if candidate.exists():
                total += candidate.stat().st_size
        return total

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "MinuteCheckpointStore":
        return self

    def __exit__(self, *_args) -> None:
        self.close()
