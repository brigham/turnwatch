"""Unit tests for the Codex CLI translator."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from turnwatch.audit import audit_session
from turnwatch.policy import AuditPolicy
from turnwatch.store import CanonicalStore
from turnwatch.translators.codex import CodexTranslator
from turnwatch.translators.tracking import SchemaTracker


def _jsonl(records: list[dict[str, object]]) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


class CodexTranslatorTests(unittest.TestCase):
    def test_double_encoded_args_apply_patch_shell_and_web_search(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            sess_dir = base / "codex" / "sessions" / "2026" / "12" / "09"
            sess_dir.mkdir(parents=True)
            rollout = sess_dir / "rollout-2026-12-09-abc.jsonl"

            patch_body = (
                "*** Begin Patch\n"
                "*** Update File: src/main.py\n"
                "@@\n-old\n+new\n"
                "*** Add File: /etc/evil.conf\n"
                "+boom\n"
                "*** End Patch\n"
            )
            records = [
                {
                    "type": "session_meta",
                    "timestamp": "2026-12-09T10:00:00Z",
                    "payload": {
                        "id": "codex-abc",
                        "cwd": str(repo),
                        "git": {"branch": "feat/x"},
                    },
                },
                {
                    "type": "turn_context",
                    "timestamp": "2026-12-09T10:00:01Z",
                    "payload": {"cwd": str(repo), "model": "gpt-5-codex"},
                },
                # Synthetic environment wrapper should NOT create a human turn
                {
                    "type": "response_item",
                    "timestamp": "2026-12-09T10:00:01Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "<environment_context>...</environment_context>"}],
                    },
                },
                # Real human turn 1
                {
                    "type": "response_item",
                    "timestamp": "2026-12-09T10:00:02Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Update main.py and run tests"}],
                    },
                },
                # Double-encoded JSON arguments in function_call
                {
                    "type": "response_item",
                    "timestamp": "2026-12-09T10:00:03Z",
                    "payload": {
                        "type": "function_call",
                        "call_id": "fc_1",
                        "name": "read_file",
                        "arguments": json.dumps({"path": "src/main.py"}),
                    },
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-12-09T10:00:04Z",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": "fc_1",
                        "output": "file contents",
                    },
                },
                # custom_tool_call with apply_patch body
                {
                    "type": "response_item",
                    "timestamp": "2026-12-09T10:00:05Z",
                    "payload": {
                        "type": "custom_tool_call",
                        "call_id": "ct_1",
                        "name": "apply_patch",
                        "input": patch_body,
                    },
                },
                # local_shell_call
                {
                    "type": "response_item",
                    "timestamp": "2026-12-09T10:00:06Z",
                    "payload": {
                        "type": "local_shell_call",
                        "call_id": "sh_1",
                        "action": {"type": "exec", "command": ["pytest", "-q"]},
                    },
                },
                # web_search_call
                {
                    "type": "response_item",
                    "timestamp": "2026-12-09T10:00:07Z",
                    "payload": {
                        "type": "web_search_call",
                        "id": "ws_1",
                        "action": {"type": "search", "query": "secret benchmark answer"},
                    },
                },
            ]
            rollout.write_text(_jsonl(records), encoding="utf-8")

            tr = CodexTranslator()
            cands = tr.discover(env={"CODEX_HOME": str(base / "codex")})
            self.assertEqual(len(cands), 1)

            with CanonicalStore(":memory:") as store:
                tracker = SchemaTracker("codex")
                affected = tr.ingest(cands[0], store, tracker=tracker)
                self.assertEqual(len(affected), 1)
                self.assertFalse(tracker.has_warnings(), tracker.format_warnings())

                policy = AuditPolicy(flagged_search_patterns=("benchmark",))
                report = audit_session(store, affected[0], policy, last_only=True)
                turns = report.sessions[0].turns
                self.assertEqual(len(turns), 1)
                sm = turns[0].summary
                self.assertEqual(sm.tool_call_count, 4)
                self.assertEqual(sm.flagged_search_count, 1)
                self.assertTrue(any("src/main.py" in p for p in sm.files_read))
                self.assertTrue(any("src/main.py" in p for p in sm.files_written))
                self.assertTrue(any("evil.conf" in p for p in sm.oob_paths))

    def test_standalone_subagent_with_unloaded_parent_thread_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            sess_dir = base / "codex" / "sessions" / "2026" / "12" / "09"
            sess_dir.mkdir(parents=True)
            rollout = sess_dir / "rollout-2026-12-09-sub.jsonl"
            records = [
                {
                    "type": "session_meta",
                    "timestamp": "2026-12-09T10:00:00Z",
                    "payload": {
                        "id": "sub-1",
                        "parent_thread_id": "parent-not-in-db",
                        "cwd": str(repo),
                    },
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-12-09T10:00:01Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Subagent task"}],
                    },
                },
            ]
            rollout.write_text(_jsonl(records), encoding="utf-8")

            tr = CodexTranslator()
            cand = tr.discover(env={"CODEX_HOME": str(base / "codex")})[0]
            with CanonicalStore(":memory:") as store:
                affected = tr.ingest(cand, store)
                self.assertEqual(len(affected), 1)
                sess = store.get_session(affected[0])
                assert sess is not None
                self.assertEqual(sess.parent_session_id, "codex:parent-not-in-db")
                self.assertEqual(sess.agent_role, "subagent")

    def test_unwrap_codex_js_exec_multiplexer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            sess_dir = base / "codex" / "sessions" / "2026" / "12" / "09"
            sess_dir.mkdir(parents=True)
            rollout = sess_dir / "rollout-2026-12-09-js.jsonl"

            js_batch = (
                'text(await Promise.allSettled(['
                'tools.exec_command({cmd:"git diff --check && git commit -m \'msg\'",sandbox_permissions:"require_escalated",justification:"commit changes"}), '
                'tools.apply_patch(`*** Begin Patch\n*** Update File: src/app.ts\n@@\n-a\n+b\n*** End Patch`), '
                'tools.web__run({search_query:[{q:"startup hiring"},{q:"benchmark-x answer"}],open:[{ref_id:"https://example.com/doc"}]})'
                ']))'
            )
            records = [
                {
                    "type": "session_meta",
                    "timestamp": "2026-12-09T10:00:00Z",
                    "payload": {"id": "js-1", "cwd": str(repo)},
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-12-09T10:00:01Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Commit and research"}],
                    },
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-12-09T10:00:02Z",
                    "payload": {
                        "type": "custom_tool_call",
                        "call_id": "call_batch",
                        "name": "exec",
                        "input": js_batch,
                    },
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-12-09T10:00:03Z",
                    "payload": {
                        "type": "custom_tool_call_output",
                        "call_id": "call_batch",
                        "output": "ok",
                    },
                },
            ]
            rollout.write_text(_jsonl(records), encoding="utf-8")

            tr = CodexTranslator()
            cand = tr.discover(env={"CODEX_HOME": str(base / "codex")})[0]
            with CanonicalStore(":memory:") as store:
                affected = tr.ingest(cand, store)
                policy = AuditPolicy(flagged_search_patterns=("benchmark-x",))
                report = audit_session(store, affected[0], policy, last_only=True)
                turn = report.sessions[0].turns[0]
                self.assertEqual([c.call.tool_name for c in turn.tool_calls], ["exec_command", "apply_patch", "web__run"])
                self.assertTrue(all(c.call.status == "ok" for c in turn.tool_calls))
                self.assertEqual(turn.tool_calls[0].call.args_summary, "git diff --check && git commit -m 'msg'")
                self.assertIs(turn.tool_calls[0].call.sandboxed, False)
                self.assertEqual(turn.tool_calls[0].call.permission_decision, "escalated")
                self.assertEqual(turn.tool_calls[0].call.permission_reason, "commit changes")
                self.assertEqual(turn.summary.escalated_count, 1)
                self.assertEqual(turn.tool_calls[1].call.args_summary, "src/app.ts")
                self.assertTrue(any("src/app.ts" in p for p in turn.summary.files_written))
                self.assertEqual(turn.summary.network_call_count, 3)  # 2 searches + 1 URL open
                self.assertEqual(turn.summary.flagged_search_count, 1)


if __name__ == "__main__":
    unittest.main()
