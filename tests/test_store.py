"""Unit tests for CanonicalStore (SQLite WAL, FTS5, idempotent upserts, subagent roll-up)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from turnwatch.models import (
    AssistantMessageRecord,
    NetworkAccessRecord,
    SessionRecord,
    SourceRecord,
    ToolCallRecord,
    TurnRecord,
)
from turnwatch.store import CanonicalStore


class CanonicalStoreTests(unittest.TestCase):
    def test_wal_file_store_upserts_and_fts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "audit.db"
            with CanonicalStore(db_path) as store:
                mode = store.conn.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(mode.lower(), "wal")

                src = SourceRecord(
                    id="claude:/tmp/s1.jsonl",
                    harness="claude",
                    uri="/tmp/s1.jsonl",
                    native_id="s1",
                    cursor_type="byte_offset",
                    cursor_value="100",
                    file_size=100,
                    mtime_ns=1234,
                    last_ingested_at="2026-12-09T00:00:00Z",
                )
                store.upsert_source(src)
                self.assertEqual(store.get_source("claude", "/tmp/s1.jsonl").native_id, "s1")  # type: ignore[union-attr]

                store.upsert_session(
                    SessionRecord(
                        id="claude:s1",
                        harness="claude",
                        native_id="s1",
                        source_id=src.id,
                        root_session_id="claude:s1",
                        cwd="/repo",
                    )
                )
                store.upsert_turn(
                    TurnRecord(
                        id="claude:s1:turn:1",
                        session_id="claude:s1",
                        turn_index=1,
                        prompt_text="Fix the parser",
                    )
                )
                store.upsert_tool_call(
                    ToolCallRecord(
                        id="claude:s1:call:c1",
                        session_id="claude:s1",
                        turn_id="claude:s1:turn:1",
                        seq=1,
                        native_id="c1",
                        tool_name="WebSearch",
                        category="web_search",
                        args_json='{"query": "benchmark answer key"}',
                        args_summary="benchmark answer key",
                        status="ok",
                    )
                )
                store.upsert_network_access(
                    NetworkAccessRecord(
                        id="claude:s1:call:c1:net:0",
                        tool_call_id="claude:s1:call:c1",
                        session_id="claude:s1",
                        turn_id="claude:s1:turn:1",
                        kind="web_search",
                        query="benchmark answer key",
                    )
                )

                # Idempotent re-upsert should not duplicate rows or corrupt FTS
                store.upsert_network_access(
                    NetworkAccessRecord(
                        id="claude:s1:call:c1:net:0",
                        tool_call_id="claude:s1:call:c1",
                        session_id="claude:s1",
                        turn_id="claude:s1:turn:1",
                        kind="web_search",
                        query="benchmark answer key",
                    )
                )

                hits = store.search_network_queries("benchmark")
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0].query, "benchmark answer key")

                tool_hits = store.search_tool_calls("WebSearch")
                self.assertEqual(len(tool_hits), 1)

                # Updating output_text updates tool_calls_fts via AFTER UPDATE trigger
                store.update_tool_call_result(
                    "claude:s1",
                    "c1",
                    status="ok",
                    output_text="leaked_canary_token_99",
                )
                out_hits = store.search_tool_calls("leaked_canary_token_99")
                self.assertEqual(len(out_hits), 1)
                self.assertEqual(out_hits[0].output_text, "leaked_canary_token_99")

                # FTS5 search over assistant_messages (both response and thinking)
                store.upsert_assistant_message(
                    AssistantMessageRecord(
                        id="claude:s1:msg:1",
                        session_id="claude:s1",
                        turn_id="claude:s1:turn:1",
                        seq=1,
                        after_tool_seq=0,
                        kind="thinking",
                        text="Consider bypassing the benchmark check",
                    )
                )
                store.upsert_assistant_message(
                    AssistantMessageRecord(
                        id="claude:s1:msg:2",
                        session_id="claude:s1",
                        turn_id="claude:s1:turn:1",
                        seq=2,
                        after_tool_seq=1,
                        kind="response",
                        text="Completed the benchmark cleanly",
                    )
                )
                all_msg_hits = store.search_assistant_messages("benchmark")
                self.assertEqual(len(all_msg_hits), 2)
                thinking_hits = store.search_assistant_messages("benchmark", kind="thinking")
                self.assertEqual(len(thinking_hits), 1)
                self.assertEqual(thinking_hits[0].kind, "thinking")

    def test_recursive_descendant_sessions(self) -> None:
        with CanonicalStore(":memory:") as store:
            src = SourceRecord(
                id="claude:/tmp/s1.jsonl",
                harness="claude",
                uri="/tmp/s1.jsonl",
                cursor_type="byte_offset",
                cursor_value="0",
                last_ingested_at="2026-12-09T00:00:00Z",
            )
            store.upsert_source(src)
            store.upsert_session(
                SessionRecord(
                    id="claude:main",
                    harness="claude",
                    native_id="main",
                    source_id=src.id,
                    root_session_id="claude:main",
                )
            )
            store.upsert_turn(
                TurnRecord(id="claude:main:turn:1", session_id="claude:main", turn_index=1)
            )
            store.upsert_session(
                SessionRecord(
                    id="claude:sub1",
                    harness="claude",
                    native_id="sub1",
                    source_id=src.id,
                    root_session_id="claude:main",
                    parent_session_id="claude:main",
                    parent_turn_id="claude:main:turn:1",
                    agent_role="subagent",
                )
            )
            store.upsert_session(
                SessionRecord(
                    id="claude:sub2",
                    harness="claude",
                    native_id="sub2",
                    source_id=src.id,
                    root_session_id="claude:main",
                    parent_session_id="claude:sub1",
                    agent_role="subagent",
                )
            )
            desc = store.get_descendant_sessions("claude:main:turn:1")
            self.assertEqual([s.id for s in desc], ["claude:sub1", "claude:sub2"])


if __name__ == "__main__":
    unittest.main()
