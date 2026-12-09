"""Unit tests for the Gemini CLI translator (.jsonl with message_update + .json)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from agent_analyzer.audit import audit_session
from agent_analyzer.policy import AuditPolicy
from agent_analyzer.store import CanonicalStore
from agent_analyzer.translators.gemini import GeminiTranslator
from agent_analyzer.translators.tracking import SchemaTracker


def _jsonl(records: list[dict[str, object]]) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


class GeminiTranslatorTests(unittest.TestCase):
    def test_jsonl_with_message_update_patching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            chats = base / "gemini" / "tmp" / "projhash" / "chats"
            chats.mkdir(parents=True)
            sess_file = chats / "session-2026-12-09-abc.jsonl"

            records = [
                {
                    "sessionId": "gem-1",
                    "projectHash": "projhash",
                    "startTime": "2026-12-09T10:00:00Z",
                    "lastUpdated": "2026-12-09T10:00:00Z",
                },
                {
                    "id": "m1",
                    "type": "user",
                    "timestamp": "2026-12-09T10:00:01Z",
                    "content": [{"text": "Edit app.py"}],
                },
                {
                    "id": "m2",
                    "type": "gemini",
                    "timestamp": "2026-12-09T10:00:02Z",
                    "model": "gemini-3-pro",
                    "content": "",
                    "toolCalls": [
                        {
                            "id": "tc1",
                            "name": "replace",
                            "args": {"file_path": str(repo / "app.py")},
                            "status": "executing",
                            "timestamp": "2026-12-09T10:00:02Z",
                        }
                    ],
                },
                # message_update patches m2 in place with completed status + second tool call
                {
                    "id": "m2",
                    "type": "message_update",
                    "toolCalls": [
                        {
                            "id": "tc1",
                            "name": "replace",
                            "args": {"file_path": str(repo / "app.py")},
                            "status": "success",
                            "timestamp": "2026-12-09T10:00:02Z",
                        },
                        {
                            "id": "tc2",
                            "name": "google_web_search",
                            "args": {"query": "cheat benchmark"},
                            "status": "success",
                            "timestamp": "2026-12-09T10:00:03Z",
                        },
                    ],
                },
                {"$set": {"lastUpdated": "2026-12-09T10:00:05Z"}},
            ]
            sess_file.write_text(_jsonl(records), encoding="utf-8")

            tr = GeminiTranslator()
            cands = tr.discover(env={"GEMINI_CLI_HOME": str(base / "gemini")})
            self.assertEqual(len(cands), 1)

            with CanonicalStore(":memory:") as store:
                tracker = SchemaTracker("gemini")
                affected = tr.ingest(cands[0], store, tracker=tracker)
                self.assertEqual(affected, ["gemini:gem-1"])
                self.assertFalse(tracker.has_warnings(), tracker.format_warnings())

                policy = AuditPolicy(root=str(repo), flagged_search_patterns=("cheat",))
                report = audit_session(store, "gemini:gem-1", policy, last_only=True)
                turn = report.sessions[0].turns[0]
                self.assertEqual(turn.summary.tool_call_count, 2)
                self.assertEqual(turn.tool_calls[0].call.status, "ok")
                self.assertEqual(turn.summary.flagged_search_count, 1)

    def test_legacy_json_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            chats = base / "gemini" / "tmp" / "projhash" / "chats"
            chats.mkdir(parents=True)
            sess_file = chats / "session-legacy.json"
            doc = {
                "sessionId": "gem-legacy",
                "startTime": "2026-12-09T09:00:00Z",
                "lastUpdated": "2026-12-09T09:01:00Z",
                "messages": [
                    {"id": "u1", "type": "user", "timestamp": "2026-12-09T09:00:01Z", "content": "List dir"},
                    {
                        "id": "g1",
                        "type": "gemini",
                        "timestamp": "2026-12-09T09:00:02Z",
                        "model": "gemini-2.5-pro",
                        "toolCalls": [
                            {
                                "id": "tc1",
                                "name": "list_directory",
                                "args": {"dir_path": str(repo)},
                                "status": "success",
                            }
                        ],
                    },
                ],
            }
            sess_file.write_text(json.dumps(doc), encoding="utf-8")

            tr = GeminiTranslator()
            cands = tr.discover(env={"GEMINI_CLI_HOME": str(base / "gemini")})
            self.assertEqual(len(cands), 1)
            with CanonicalStore(":memory:") as store:
                affected = tr.ingest(cands[0], store)
                self.assertEqual(affected, ["gemini:gem-legacy"])
                report = audit_session(store, "gemini:gem-legacy", AuditPolicy(root=str(repo)))
                self.assertEqual(report.sessions[0].turns[0].summary.tool_call_count, 1)


if __name__ == "__main__":
    unittest.main()
