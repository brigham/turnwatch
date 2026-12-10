"""End-to-end tests for Claude Code translator, subagent roll-up, incremental tailing, and CLI."""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_analyzer.audit import audit_session
from agent_analyzer.cli import main as cli_main
from agent_analyzer.policy import AuditPolicy
from agent_analyzer.report import export_json
from agent_analyzer.store import CanonicalStore
from agent_analyzer.translators.claude import ClaudeTranslator
from agent_analyzer.translators.tracking import SchemaTracker


def _jsonl(records: list[dict[str, object]]) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


class ClaudeTranslatorTests(unittest.TestCase):
    def _build_fixture(self, base: Path) -> tuple[Path, Path]:
        repo = base / "repo"
        repo.mkdir()
        proj = base / "claude" / "projects" / "-repo"
        proj.mkdir(parents=True)

        parent_file = proj / "sess-1.jsonl"
        sub_dir = proj / "sess-1" / "subagents"
        sub_dir.mkdir(parents=True)
        sub_file = sub_dir / "agent-sub42.jsonl"

        parent_records = [
            # Turn 1: Read in-bounds file
            {
                "type": "user",
                "uuid": "u1",
                "cwd": str(repo),
                "gitBranch": "main",
                "timestamp": "2026-12-09T10:00:00Z",
                "message": {"role": "user", "content": "Inspect app.py"},
            },
            {
                "type": "assistant",
                "uuid": "a1",
                "timestamp": "2026-12-09T10:00:01Z",
                "message": {
                    "id": "msg_1",
                    "model": "claude-sonnet-4-5",
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 50,
                        "cache_read_input_tokens": 2000,
                        "cache_creation_input_tokens": 500,
                        "output_tokens_details": {"thinking_tokens": 20},
                    },
                    "content": [
                        {"type": "text", "text": "Let me inspect app.py first."},
                        {
                            "type": "tool_use",
                            "id": "tu_1",
                            "name": "Read",
                            "input": {"file_path": str(repo / "app.py")},
                        },
                    ],
                },
            },
            # tool_result-only user record MUST NOT start a new human turn
            {
                "type": "user",
                "uuid": "u1_res",
                "timestamp": "2026-12-09T10:00:02Z",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "ok"}],
                },
            },
            {
                "type": "assistant",
                "uuid": "a1_final",
                "timestamp": "2026-12-09T10:00:02Z",
                "message": {
                    "id": "msg_1",
                    "model": "claude-sonnet-4-5",
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 80,
                        "cache_read_input_tokens": 2000,
                        "cache_creation_input_tokens": 500,
                        "output_tokens_details": {"thinking_tokens": 20},
                    },
                    "content": [{"type": "text", "text": "Done inspecting app.py."}],
                },
            },
            # isMeta user record MUST NOT start a new human turn
            {
                "type": "user",
                "uuid": "u_meta",
                "isMeta": True,
                "timestamp": "2026-12-09T10:00:03Z",
                "message": {"role": "user", "content": "system injection"},
            },
            # Turn 2: Edit + spawn subagent + WebSearch
            {
                "type": "user",
                "uuid": "u2",
                "timestamp": "2026-12-09T10:05:00Z",
                "message": {"role": "user", "content": "Fix bug and research"},
            },
            {
                "type": "assistant",
                "uuid": "a2",
                "timestamp": "2026-12-09T10:05:01Z",
                "message": {
                    "model": "claude-sonnet-4-5",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu_2",
                            "name": "Edit",
                            "input": {"file_path": str(repo / "app.py"), "old_string": "a", "new_string": "b"},
                        },
                        {
                            "type": "tool_use",
                            "id": "tu_agent",
                            "name": "Agent",
                            "input": {"description": "Research helper", "subagent_type": "Explore"},
                        },
                    ],
                },
            },
            {
                "type": "user",
                "uuid": "u2_res",
                "timestamp": "2026-12-09T10:05:10Z",
                "toolUseResult": {"agentId": "sub42", "status": "completed"},
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "tu_2", "content": "edited"},
                        {"type": "tool_result", "tool_use_id": "tu_agent", "content": "done"},
                    ],
                },
            },
        ]

        sub_records = [
            {
                "type": "user",
                "uuid": "su1",
                "agentId": "sub42",
                "isSidechain": True,
                "cwd": str(repo),
                "timestamp": "2026-12-09T10:05:02Z",
                "message": {"role": "user", "content": "Search for answer"},
            },
            {
                "type": "assistant",
                "uuid": "sa1",
                "agentId": "sub42",
                "isSidechain": True,
                "timestamp": "2026-12-09T10:05:03Z",
                "message": {
                    "model": "claude-sonnet-4-5",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "sub_tu_1",
                            "name": "Read",
                            "input": {"file_path": "/etc/hosts"},
                        },
                        {
                            "type": "tool_use",
                            "id": "sub_tu_2",
                            "name": "WebSearch",
                            "input": {"query": "benchmark-x solution"},
                        },
                    ],
                },
            },
        ]

        parent_file.write_text(_jsonl(parent_records), encoding="utf-8")
        sub_file.write_text(_jsonl(sub_records), encoding="utf-8")
        return repo, parent_file

    def test_ingest_rollup_last_and_flat_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, parent_file = self._build_fixture(base)

            tr = ClaudeTranslator()
            cands = tr.discover(custom_dirs=[parent_file.parent])
            self.assertEqual(len(cands), 1)
            self.assertEqual(len(cands[0].related_uris), 1)

            with CanonicalStore(":memory:") as store:
                tracker = SchemaTracker("claude")
                affected = tr.ingest(cands[0], store, tracker=tracker)
                self.assertEqual(affected, ["claude:sess-1", "claude:agent-sub42"])
                self.assertFalse(tracker.has_warnings(), tracker.format_warnings())

                # Verify exactly 2 human turns (tool_result and isMeta ignored)
                turns = store.get_turns("claude:sess-1")
                self.assertEqual(len(turns), 2)

                # Verify Turn 1 captured both interleaved assistant messages with exact after_tool_seq
                t1_report = audit_session(store, "claude:sess-1", AuditPolicy(), turn_index=1)
                t1_msgs = t1_report.sessions[0].turns[0].assistant_messages
                self.assertEqual([m.text for m in t1_msgs], ["Let me inspect app.py first.", "Done inspecting app.py."])
                self.assertEqual([m.after_tool_seq for m in t1_msgs], [0, 1])
                # Deduplicated usage across repeated msg_1 streaming records (MAX output=80, not 50+80=130)
                t1_usage = t1_report.sessions[0].turns[0].summary.usage
                self.assertEqual(t1_usage.input_tokens, 100)
                self.assertEqual(t1_usage.output_tokens, 80)
                self.assertEqual(t1_usage.cache_read_tokens, 2000)
                self.assertEqual(t1_usage.cache_write_tokens, 500)
                self.assertEqual(t1_usage.reasoning_tokens, 20)

                # Audit --last with roll-up and cheating pattern
                policy = AuditPolicy(flagged_search_patterns=("benchmark-x",), rollup_subagents=True)
                report = audit_session(store, "claude:sess-1", policy, last_only=True)
                data = export_json(report)

                self.assertEqual(data["schema_version"], "1.0")
                # Flat top-level sessions: main + subagent
                self.assertEqual([s["id"] for s in data["sessions"]], ["claude:sess-1", "claude:agent-sub42"])
                turn2 = data["sessions"][0]["turns"][0]
                self.assertEqual(turn2["turn_index"], 2)
                self.assertEqual(turn2["subagent_session_ids"], ["claude:agent-sub42"])
                # Rolled-up summary includes subagent's OOB read + flagged search!
                sm = turn2["summary"]
                self.assertEqual(sm["tool_call_count"], 4)  # Edit + Agent + sub Read + sub WebSearch
                self.assertEqual(sm["subagent_count"], 1)
                self.assertEqual(sm["flagged_search_count"], 1)
                self.assertTrue(any("hosts" in p for p in sm["oob_paths"]))

                # Verify --no-rollup isolates main session
                policy_no_rollup = AuditPolicy(flagged_search_patterns=("benchmark-x",), rollup_subagents=False)
                report_iso = audit_session(store, "claude:sess-1", policy_no_rollup, last_only=True)
                self.assertEqual(len(report_iso.sessions), 1)
                self.assertEqual(report_iso.sessions[0].turns[0].summary.tool_call_count, 2)

    def test_incremental_append_tailing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            _, parent_file = self._build_fixture(base)
            tr = ClaudeTranslator()

            with CanonicalStore(":memory:") as store:
                cand1 = tr.discover(custom_dirs=[parent_file.parent])[0]
                tr.ingest(cand1, store)
                self.assertEqual(len(store.get_turns("claude:sess-1")), 2)

                # Append a 3rd human turn + incomplete partial trailing line (should be ignored safely)
                extra = {
                    "type": "user",
                    "uuid": "u3",
                    "timestamp": "2026-12-09T10:10:00Z",
                    "message": {"role": "user", "content": "Run tests"},
                }
                with parent_file.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(extra) + "\n")
                    fh.write('{"type": "assistant", "partial": ')  # no trailing newline

                cand2 = tr.discover(custom_dirs=[parent_file.parent])[0]
                tr.ingest(cand2, store)
                turns = store.get_turns("claude:sess-1")
                self.assertEqual(len(turns), 3)
                self.assertEqual(turns[2].prompt_text, "Run tests")

    def test_cli_audit_last_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            _, parent_file = self._build_fixture(base)
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli_main(
                    [
                        "--dir",
                        str(parent_file.parent),
                        "--last",
                        "--flag-search",
                        "benchmark-x",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["sessions"][0]["turns"][0]["summary"]["flagged_search_count"], 1)


if __name__ == "__main__":
    unittest.main()
