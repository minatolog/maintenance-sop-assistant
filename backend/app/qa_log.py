"""Append-only local query log for retrieval/answer review. Never sent anywhere."""

from __future__ import annotations

import json
import threading
from pathlib import Path

_LOCK = threading.Lock()


def append(path, record: dict) -> None:
    """Append one JSON record. Callers may ignore OSError: logging is best effort."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    with _LOCK, target.open("a", encoding="utf-8") as handle:
        handle.write(line)


def read(path) -> list[dict]:
    """Read back valid records; malformed lines (for example a truncated line) are skipped."""
    records = []
    try:
        with Path(path).open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    records.append(record)
    except OSError:
        pass
    return records
