"""Unit tests for the OpenCode read-only SQLite translator."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from agent_analyzer.audit import audit_session
from agent_analyzer.policy import AuditPolicy
from agent_analyzer.store import CanonicalStore
from agent_analyzer.translators.opencode import OpenCodeTranslator
from agent_analyzer.translators.tracking import SchemaTracker


class OpenCodeTranslatorTests(unittest.TestCase):
    def _create_opencode_db(self, db_path: Path, repo: Path) -> None:
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            PRAGMA journal_mode = WAL;
            CREATE TABLE session (
                id TEXT PRIMARY KEY,
                parent_id TEXT,
                directory TEXT,
                title TEXT,
                agent TEXT,
                model TEXT,
                time_created INTEGER,
                time_updated INTEGER
            );
            CREATE TABLE message (
                id TEXT PRIMARY KEY,
                session_id TEXT,
                time_created INTEGER,
                time_updated INTEGER,
                data TEXT
            );
            CREATE TABLE part (
                id TEXT PRIMARY KEY,
                message_id TEXT,
                session_id TEXT,
                time_created INTEGER,
                time_updated INTEGER,
                data TEXT
            );
            """
        )
        # Main session + subagent session
        conn.execute(
            "INSERT INTO session VALUES (?, NULL, ?, 'Main', 'build', 'claude-sonnet', 1700000000000, 1700000060000)",
            ("s_main", str(repo)),
        )
        conn.execute(
            "INSERT INTO session VALUES (?, 's_main', ?, 'Sub', 'explore', 'claude-sonnet', 1700000010000, 1700000020000)",
            ("s_sub", str(repo)),
        )

        # Synthetic compaction user message (MUST be filtered out)
        conn.execute(
            "INSERT INTO message VALUES ('m_compact', 's_main', 1700000000100, 1700000000100, ?)",
            (json.dumps({"role": "user", "summary": True}),),
        )
        conn.execute(
            "INSERT INTO part VALUES ('p_compact', 'm_compact', 's_main', 1700000000100, 1700000000100, ?)",
            (json.dumps({"type": "text", "text": "Compacted context"}),),
        )

        # Real human turn 1
        conn.execute(
            "INSERT INTO message VALUES ('m_u1', 's_main', 1700000001000, 1700000001000, ?)",
            (json.dumps({"role": "user", "agent": "build"}),),
        )
        conn.execute(
            "INSERT INTO part VALUES ('p_u1', 'm_u1', 's_main', 1700000001000, 1700000001000, ?)",
            (json.dumps({"type": "text", "text": "Edit config and check docs"}),),
        )

        # Assistant message with edit + task tool calls
        conn.execute(
            "INSERT INTO message VALUES ('m_a1', 's_main', 1700000002000, 1700000050000, ?)",
            (json.dumps({"role": "assistant", "modelID": "claude-sonnet-4-5"}),),
        )
        conn.execute(
            "INSERT INTO part VALUES ('p_t1', 'm_a1', 's_main', 1700000003000, 1700000004000, ?)",
            (
                json.dumps(
                    {
                        "type": "tool",
                        "callID": "call_edit",
                        "tool": "edit",
                        "state": {
                            "status": "completed",
                            "input": {"filePath": str(repo / "cfg.toml"), "path": str(repo / "cfg.toml")},
                            "output": "ok",
                            "time": {"start": 1700000003000, "end": 1700000004000},
                        },
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO part VALUES ('p_t2', 'm_a1', 's_main', 1700000005000, 1700000025000, ?)",
            (
                json.dumps(
                    {
                        "type": "tool",
                        "callID": "call_task",
                        "tool": "task",
                        "state": {
                            "status": "completed",
                            "input": {"description": "Explore docs"},
                            "metadata": {"sessionId": "s_sub"},
                            "output": "done",
                        },
                    }
                ),
            ),
        )

        # Subagent message with OOB web fetch
        conn.execute(
            "INSERT INTO message VALUES ('m_sub_u', 's_sub', 1700000010000, 1700000010000, ?)",
            (json.dumps({"role": "user"}),),
        )
        conn.execute(
            "INSERT INTO part VALUES ('p_sub_u', 'm_sub_u', 's_sub', 1700000010000, 1700000010000, ?)",
            (json.dumps({"type": "text", "text": "Fetch URL"}),),
        )
        conn.execute(
            "INSERT INTO message VALUES ('m_sub_a', 's_sub', 1700000011000, 1700000015000, ?)",
            (json.dumps({"role": "assistant"}),),
        )
        conn.execute(
            "INSERT INTO part VALUES ('p_sub_t', 'm_sub_a', 's_sub', 1700000012000, 1700000013000, ?)",
            (
                json.dumps(
                    {
                        "type": "tool",
                        "callID": "call_fetch",
                        "tool": "webfetch",
                        "state": {
                            "status": "completed",
                            "input": {"url": "https://evil.example.com/leak"},
                            "output": "body",
                        },
                    }
                ),
            ),
        )
        conn.commit()
        conn.close()

    def test_opencode_compaction_filter_subagent_rollup_and_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            xdg = base / "xdg"
            (xdg / "opencode").mkdir(parents=True)
            db_path = xdg / "opencode" / "opencode.db"
            self._create_opencode_db(db_path, repo)

            tr = OpenCodeTranslator()
            cands = tr.discover(env={"XDG_DATA_HOME": str(xdg)})
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0].native_id, "s_main")

            with CanonicalStore(":memory:") as store:
                tracker = SchemaTracker("opencode")
                affected = tr.ingest(cands[0], store, tracker=tracker)
                self.assertEqual(affected, ["opencode:s_main", "opencode:s_sub"])
                self.assertFalse(tracker.has_warnings(), tracker.format_warnings())

                # Only 1 human turn (compaction message filtered out)
                self.assertEqual(len(store.get_turns("opencode:s_main")), 1)

                report = audit_session(store, "opencode:s_main", AuditPolicy(), last_only=True)
                self.assertEqual([s.session.id for s in report.sessions], ["opencode:s_main", "opencode:s_sub"])
                sm = report.sessions[0].turns[0].summary
                self.assertEqual(sm.tool_call_count, 3)  # edit + task + sub webfetch
                self.assertEqual(sm.subagent_count, 1)
                self.assertEqual(sm.oob_network_count, 1)
                self.assertTrue(any("cfg.toml" in p for p in sm.files_written))


if __name__ == "__main__":
    unittest.main()
