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


CHECKPOINT_FORMAT_VERSION = 1
DEFAULT_MAX_AGE_DAYS = 7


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


class MinuteCheckpointStore:
    """Durable per-stock minute results; never stores raw minute bars."""

    def __init__(
        self,
        reducers: Sequence[str],
        dates: Sequence[pd.Timestamp],
        instruments: Sequence[str],
        row_count: int,
        root: str | Path | None = None,
    ):
        self.root = _checkpoint_root(root)
        self.root.mkdir(parents=True, exist_ok=True)
        _cleanup_expired(self.root)
        payload = {
            "version": CHECKPOINT_FORMAT_VERSION,
            "reducers": list(reducers),
            "dates": _dates_digest(dates),
            "instruments": hashlib.sha256("\n".join(sorted(instruments)).encode()).hexdigest(),
            "row_count": int(row_count),
        }
        self.signature = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
        self.path = self.root / f"{self.signature[:24]}.sqlite3"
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
        if existing is not None and existing[0] != self.signature:
            raise RuntimeError(f"Minute checkpoint signature mismatch: {self.path}")
        self.connection.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES('signature', ?)",
            (self.signature,),
        )
        self.connection.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES('payload', ?)",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True),),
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
        buffer = io.BytesIO()
        np.savez_compressed(
            buffer,
            **{name: np.asarray(value, dtype=np.float64) for name, value in values.items()},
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
