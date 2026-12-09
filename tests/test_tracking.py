"""Unit tests for optional SchemaTracker / TrackedDict drift detection."""

from __future__ import annotations

import sqlite3
import unittest

from agent_analyzer.translators.tracking import (
    SchemaTracker,
    TrackedDict,
    ignore,
    ignore_all,
    parse_json,
)


class SchemaTrackerTests(unittest.TestCase):
    def test_zero_overhead_plain_dict_when_tracker_is_none(self) -> None:
        obj = parse_json('{"a": 1, "b": {"c": 2}}', None)
        self.assertIs(type(obj), dict)
        self.assertIs(type(obj["b"]), dict)
        # ignore/ignore_all are safe no-ops on plain dicts
        ignore("not needed", obj, "a")
        ignore_all("opaque", obj["b"])

    def test_tracks_unread_keys_and_respects_ignore(self) -> None:
        tracker = SchemaTracker("claude")
        for _ in range(3):
            obj = parse_json('{"used": 1, "ignored": 2, "surprise": 3, "nested": {"x": 4}}', tracker)
            self.assertIsInstance(obj, TrackedDict)
            _ = obj.get("used")
            ignore("explicitly unused", obj, "ignored")
            ignore_all("opaque nested payload", obj["nested"])
            tracker.collect(obj, "rec")

        self.assertEqual(tracker.unread_fields[("claude", "rec.surprise")], 3)
        self.assertNotIn(("claude", "rec.used"), tracker.unread_fields)
        self.assertNotIn(("claude", "rec.ignored"), tracker.unread_fields)
        self.assertNotIn(("claude", "rec.nested.x"), tracker.unread_fields)
        warnings = tracker.format_warnings()
        self.assertTrue(any("rec.surprise (3x)" in w for w in warnings))

    def test_sqlite_schema_drift_detection(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE session (id TEXT, directory TEXT, new_col TEXT)")
        conn.execute("CREATE TABLE todo (id TEXT)")
        conn.execute("CREATE TABLE session_v3 (id TEXT)")

        tracker = SchemaTracker("opencode")
        tracker.check_sqlite_schema(
            conn,
            read_tables=["session"],
            ignored_tables={"todo": "UI task list"},
            read_columns={"session": ["id", "directory"]},
            ignored_columns={"session": {}},
        )
        conn.close()

        self.assertEqual(tracker.unknown_tables["opencode:session_v3"], 1)
        self.assertEqual(tracker.unknown_columns[("opencode:session", "new_col")], 1)


if __name__ == "__main__":
    unittest.main()
