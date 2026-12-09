"""Optional, zero-overhead-when-off schema-drift detection for JSON and SQLite translators."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
import json
import sqlite3
from typing import Any


class TrackedDict(dict[str, Any]):
    """A dict subclass that records which keys were read or explicitly ignored."""

    __slots__ = ("_read", "_ignored", "_ignore_all")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._read: set[str] = set()
        self._ignored: set[str] = set()
        self._ignore_all: bool = False

    def __getitem__(self, key: str) -> Any:
        self._read.add(key)
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        if super().__contains__(key):
            self._read.add(key)
            return super().__getitem__(key)
        return default

    def __contains__(self, key: object) -> bool:
        if isinstance(key, str) and super().__contains__(key):
            self._read.add(key)
        return super().__contains__(key)

    def pop(self, key: str, *args: Any) -> Any:
        self._read.add(key)
        return super().pop(key, *args)

    def items(self) -> Any:
        self._read.update(super().keys())
        return super().items()

    def values(self) -> Any:
        self._read.update(super().keys())
        return super().values()

    def ignore(self, *keys: str) -> None:
        self._ignored.update(keys)

    def ignore_all(self) -> None:
        self._ignore_all = True

    def unread_keys(self) -> set[str]:
        if self._ignore_all:
            return set()
        return set(super().keys()) - self._read - self._ignored


class SchemaTracker:
    """Aggregates deduplicated schema-drift warnings across a translation run."""

    def __init__(self, harness: str) -> None:
        self.harness = harness
        self.unread_fields: Counter[tuple[str, str]] = Counter()
        self.unknown_values: Counter[tuple[str, str]] = Counter()
        self.unknown_tables: Counter[str] = Counter()
        self.unknown_columns: Counter[tuple[str, str]] = Counter()

    def parse_json(self, raw: str) -> Any:
        return json.loads(raw, object_hook=TrackedDict)

    def collect(self, obj: Any, context: str = "") -> None:
        """Walk a parsed JSON structure and record any unread keys."""
        if isinstance(obj, TrackedDict):
            if obj._ignore_all:
                return
            for key in obj.unread_keys():
                path = f"{context}.{key}" if context else key
                self.unread_fields[(self.harness, path)] += 1
            for key in list(dict.keys(obj)):
                if key in obj._ignored:
                    continue
                val = dict.__getitem__(obj, key)
                if isinstance(val, (TrackedDict, list)):
                    child_ctx = f"{context}.{key}" if context else key
                    self.collect(val, child_ctx)
        elif isinstance(obj, list):
            child_ctx = f"{context}[]" if context else "[]"
            for item in obj:
                if isinstance(item, (TrackedDict, list)):
                    self.collect(item, child_ctx)

    def record_unknown(self, kind: str, value: str) -> None:
        """Record an unrecognized discriminator (e.g., record type or tool name)."""
        self.unknown_values[(f"{self.harness}:{kind}", value)] += 1

    def check_sqlite_schema(
        self,
        conn: sqlite3.Connection,
        read_tables: Iterable[str],
        ignored_tables: Mapping[str, str],
        read_columns: Mapping[str, Iterable[str]],
        ignored_columns: Mapping[str, Mapping[str, str]],
    ) -> None:
        """Inspect SQLite tables and columns once and record any unhandled schema elements."""
        known_tables = set(read_tables) | set(ignored_tables.keys())
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        for (table_name,) in rows:
            if table_name not in known_tables:
                self.unknown_tables[f"{self.harness}:{table_name}"] += 1

        for table_name in read_tables:
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table_name})").fetchall()]
            if not cols:
                continue
            known_cols = set(read_columns.get(table_name, ())) | set(
                ignored_columns.get(table_name, {}).keys()
            )
            for col in cols:
                if col not in known_cols:
                    self.unknown_columns[(f"{self.harness}:{table_name}", col)] += 1

    def format_warnings(self) -> list[str]:
        """Format deduplicated warnings sorted by frequency then key."""
        lines: list[str] = []
        for (harness, path), count in sorted(
            self.unread_fields.items(), key=lambda kv: (-kv[1], kv[0])
        ):
            lines.append(f"[schema-drift] unread field {harness}:{path} ({count}x)")
        for (kind, value), count in sorted(
            self.unknown_values.items(), key=lambda kv: (-kv[1], kv[0])
        ):
            lines.append(f"[schema-drift] unknown {kind}={value!r} ({count}x)")
        for table, count in sorted(self.unknown_tables.items()):
            lines.append(f"[schema-drift] unhandled sqlite table {table} ({count}x)")
        for (table, col), count in sorted(self.unknown_columns.items()):
            lines.append(f"[schema-drift] unhandled sqlite column {table}.{col} ({count}x)")
        return lines

    def has_warnings(self) -> bool:
        return bool(
            self.unread_fields
            or self.unknown_values
            or self.unknown_tables
            or self.unknown_columns
        )


def parse_json(raw: str, tracker: SchemaTracker | None) -> Any:
    """Parse JSON with zero wrapper overhead when `tracker` is None."""
    if tracker is None:
        return json.loads(raw)
    return tracker.parse_json(raw)


def ignore(reason: str, obj: Any, *keys: str) -> None:
    """Explicitly mark JSON keys as intentionally unused, documenting why."""
    del reason  # documented at call sites; zero runtime cost when tracking is off
    if type(obj) is dict:
        return
    if isinstance(obj, TrackedDict):
        obj.ignore(*keys)


def ignore_all(reason: str, obj: Any) -> None:
    """Explicitly mark an entire JSON object or list subtree as intentionally opaque."""
    del reason
    if type(obj) is dict:
        return
    if isinstance(obj, TrackedDict):
        obj.ignore_all()
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, TrackedDict):
                item.ignore_all()
            elif isinstance(item, list):
                ignore_all("", item)
