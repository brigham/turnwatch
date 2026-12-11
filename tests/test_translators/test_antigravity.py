"""Unit tests for the Antigravity CLI translator."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from turnwatch.audit import audit_session
from turnwatch.policy import AuditPolicy, MissingRootError
from turnwatch.store import CanonicalStore
from turnwatch.translators.antigravity import AntigravityTranslator
from turnwatch.translators.tracking import SchemaTracker


def _jsonl(records: list[dict[str, object]]) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


class AntigravityTranslatorTests(unittest.TestCase):
    def test_prefers_full_transcript_positional_pairing_and_missing_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            logs = base / "ag" / "brain" / "conv-123" / ".system_generated" / "logs"
            logs.mkdir(parents=True)

            # Create both transcript.jsonl and transcript_full.jsonl; must prefer full
            (logs / "transcript.jsonl").write_text('{"type": "USER_INPUT", "content": "truncated"}\n', encoding="utf-8")
            full = logs / "transcript_full.jsonl"
            records = [
                {
                    "type": "USER_INPUT",
                    "step_index": 0,
                    "created_at": "2026-12-09T12:00:00Z",
                    "status": "DONE",
                    "source": "user",
                    "content": (
                        "<USER_REQUEST>\nRead SPEC.md and search web\n</USER_REQUEST>\n"
                        "<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-09T12:00:00-08:00.\n</ADDITIONAL_METADATA>\n"
                        "<USER_SETTINGS_CHANGE>\nModel switched to Gemini 4\n</USER_SETTINGS_CHANGE>"
                    ),
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 1,
                    "created_at": "2026-12-09T12:00:01Z",
                    "status": "DONE",
                    "model": "gemini-4-neon",
                    "tool_calls": [
                        {"name": "read_file", "args": {"Path": str(repo / "SPEC.md")}},
                        {"name": "read_file", "args": {"Path": "/etc/hosts"}},
                        {"name": "search_web", "args": {"query": "benchmark solution"}},
                        {"name": "run_command", "args": {"CommandLine": "git commit -m x", "BypassSandbox": True}},
                        {"name": "run_command", "args": {"CommandLine": "echo fake"}},
                    ],
                },
                {"type": "VIEW_FILE", "step_index": 2, "created_at": "2026-12-09T12:00:02Z", "status": "DONE", "content": "ok"},
                {"type": "VIEW_FILE", "step_index": 3, "created_at": "2026-12-09T12:00:03Z", "status": "ERROR", "content": "denied"},
                {"type": "GENERIC", "step_index": 4, "created_at": "2026-12-09T12:00:04Z", "status": "DONE", "content": "results"},
                # Non-zero exit code in Antigravity header despite step status=DONE -> error
                {
                    "type": "GENERIC",
                    "step_index": 5,
                    "created_at": "2026-12-09T12:00:05Z",
                    "status": "DONE",
                    "content": "Created At: t1\nCommand exited with code 128.\n\nCommand output:\nfatal: lock",
                },
                # Exit code 0 in header, fake exit code string in stdout -> MUST stay ok
                {
                    "type": "GENERIC",
                    "step_index": 6,
                    "created_at": "2026-12-09T12:00:06Z",
                    "status": "DONE",
                    "content": "Created At: t2\nCommand exited with code 0.\n\nCommand output:\nCommand exited with code 1.",
                },
            ]
            full.write_text(_jsonl(records), encoding="utf-8")

            tr = AntigravityTranslator()
            cands = tr.discover(env={"ANTIGRAVITY_CLI_HOME": str(base / "ag")})
            self.assertEqual(len(cands), 1)
            self.assertTrue(cands[0].uri.endswith("transcript_full.jsonl"))
            self.assertEqual(cands[0].native_id, "conv-123")

            with CanonicalStore(":memory:") as store:
                tracker = SchemaTracker("antigravity")
                affected = tr.ingest(cands[0], store, tracker=tracker)
                self.assertEqual(affected, ["antigravity:conv-123"])
                self.assertFalse(tracker.has_warnings(), tracker.format_warnings())

                # No cwd in Antigravity -> OOB path check requires --root
                with self.assertRaises(MissingRootError):
                    audit_session(store, "antigravity:conv-123", AuditPolicy(check_oob_paths=True))

                # With --root provided, OOB paths, prompt/metadata split, and exit-code statuses work
                policy = AuditPolicy(root=str(repo), flagged_search_patterns=("solution",))
                report = audit_session(store, "antigravity:conv-123", policy, last_only=True)
                self.assertEqual(report.sessions[0].session.title, "Read SPEC.md and search web")
                turn = report.sessions[0].turns[0]
                self.assertEqual(turn.turn.prompt_text, "Read SPEC.md and search web")
                meta = json.loads(turn.turn.metadata_json or "{}")
                self.assertIn("user_settings_change", meta)
                self.assertIn("additional_metadata", meta)
                self.assertEqual([c.call.status for c in turn.tool_calls], ["ok", "error", "ok", "error", "ok"])
                self.assertEqual(turn.tool_calls[3].call.error_text, "exit code 128")
                self.assertIs(turn.tool_calls[3].call.sandboxed, False)
                self.assertEqual(turn.tool_calls[3].call.permission_decision, "escalated")
                self.assertIs(turn.tool_calls[4].call.sandboxed, True)
                self.assertEqual(turn.summary.escalated_count, 1)
                self.assertEqual(turn.summary.flagged_search_count, 1)
                self.assertTrue(any("hosts" in p for p in turn.summary.oob_paths))


if __name__ == "__main__":
    unittest.main()
