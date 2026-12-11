"""Unit tests for the real-time visualizer server, API payloads, and incremental watcher."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import urlopen

from turnwatch.policy import AuditPolicy, MissingRootError
from turnwatch.server import VisualizerState, _load_static_asset, create_server
from turnwatch.store import CanonicalStore


def _jsonl(records: list[dict[str, object]]) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


class VisualizerServerTests(unittest.TestCase):
    def _make_claude_fixture(self, base: Path) -> tuple[Path, Path]:
        repo = base / "repo"
        repo.mkdir()
        proj = base / "claude" / "projects" / "-repo"
        proj.mkdir(parents=True)
        sess_file = proj / "sess-live.jsonl"
        records = [
            {
                "type": "user",
                "uuid": "u1",
                "cwd": str(repo),
                "timestamp": "2026-12-09T10:00:00Z",
                "message": {"role": "user", "content": "Read main.py"},
            },
            {
                "type": "assistant",
                "uuid": "a1",
                "timestamp": "2026-12-09T10:00:01Z",
                "message": {
                    "model": "claude-sonnet-4-5",
                    "content": [
                        {"type": "thinking", "thinking": "Let me think carefully about main.py"},
                        {
                            "type": "tool_use",
                            "id": "tu_1",
                            "name": "Read",
                            "input": {"file_path": str(repo / "main.py")},
                        },
                    ],
                },
            },
            {
                "type": "user",
                "uuid": "u1_res",
                "timestamp": "2026-12-09T10:00:02Z",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "SECRET_OUTPUT_LINE"}],
                },
            },
        ]
        sess_file.write_text(_jsonl(records), encoding="utf-8")
        return repo, sess_file

    def test_static_assets_bundled(self) -> None:
        for name in ("index.html", "styles.css", "app.js"):
            loaded = _load_static_asset(name)
            self.assertIsNotNone(loaded, f"missing static asset: {name}")
            body, _ = loaded  # type: ignore[misc]
            self.assertGreater(len(body), 100)

    def test_visualizer_state_audit_and_live_poll_broadcast(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            _, sess_file = self._make_claude_fixture(base)

            with CanonicalStore(":memory:", enable_fts=False) as store:
                state = VisualizerState(
                    store=store,
                    base_policy=AuditPolicy(),
                    harness="claude",
                    custom_dirs=[sess_file.parent],
                    poll_interval=0.05,
                )
                sessions = state.list_sessions_payload()
                self.assertEqual(len(sessions), 1)
                sid = sessions[0]["session_id"]
                self.assertEqual(sid, "claude:sess-live")

                payload = state.audit_payload(
                    session_id=sid,
                    last_only=True,
                    rollup=True,
                    root_override=None,
                    check_oob_paths=True,
                    presets=None,
                    extra_domains=(),
                    flag_patterns=(),
                )
                self.assertEqual(payload["schema_version"], "1.0")
                self.assertEqual(len(payload["sessions"][0]["turns"]), 1)
                # Off by default -> output_text is None and thinking blocks are omitted
                self.assertIsNone(payload["sessions"][0]["turns"][0]["tool_calls"][0]["output_text"])
                self.assertEqual(payload["sessions"][0]["turns"][0]["assistant_messages"], [])

                # Toggling include_outputs=True and include_thinking=True re-ingests cleanly
                payload_out = state.audit_payload(
                    session_id=sid,
                    last_only=True,
                    rollup=True,
                    root_override=None,
                    check_oob_paths=True,
                    presets=None,
                    extra_domains=(),
                    flag_patterns=(),
                    include_outputs=True,
                    include_thinking=True,
                )
                self.assertEqual(
                    payload_out["sessions"][0]["turns"][0]["tool_calls"][0]["output_text"],
                    "SECRET_OUTPUT_LINE",
                )
                msgs = payload_out["sessions"][0]["turns"][0]["assistant_messages"]
                self.assertEqual(len(msgs), 1)
                self.assertEqual(msgs[0]["kind"], "thinking")
                self.assertIn("think carefully", msgs[0]["text"])

                # Subscribe to SSE queue, append a 2nd turn, and run one poll tick
                q = state.subscribe()
                try:
                    turn2 = {
                        "type": "user",
                        "uuid": "u2",
                        "timestamp": "2026-12-09T10:05:00Z",
                        "message": {"role": "user", "content": "Second live turn"},
                    }
                    with sess_file.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(turn2) + "\n")

                    state._poll_once(rediscover=False)
                    evt = q.get(timeout=1.0)
                    self.assertEqual(evt["type"], "session_updated")
                    self.assertEqual(evt["session_id"], "claude:sess-live")

                    payload2 = state.audit_payload(
                        session_id=sid,
                        last_only=True,
                        rollup=True,
                        root_override=None,
                        check_oob_paths=True,
                        presets=None,
                        extra_domains=(),
                        flag_patterns=(),
                    )
                    self.assertEqual(payload2["sessions"][0]["turns"][0]["turn_index"], 2)
                    self.assertEqual(payload2["sessions"][0]["turns"][0]["prompt_text"], "Second live turn")
                finally:
                    state.unsubscribe(q)

    def test_missing_root_error_propagates_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            logs = base / "ag" / "brain" / "c1" / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            (logs / "transcript_full.jsonl").write_text(
                json.dumps({"type": "USER_INPUT", "step_index": 0, "content": "Hi"}) + "\n",
                encoding="utf-8",
            )
            with CanonicalStore(":memory:", enable_fts=False) as store:
                state = VisualizerState(
                    store=store,
                    base_policy=AuditPolicy(),
                    harness="antigravity",
                    custom_dirs=[base / "ag" / "brain"],
                )
                with self.assertRaises(MissingRootError):
                    state.audit_payload(
                        session_id="antigravity:c1",
                        last_only=True,
                        rollup=True,
                        root_override=None,
                        check_oob_paths=True,
                        presets=None,
                        extra_domains=(),
                        flag_patterns=(),
                    )

    def test_http_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            _, sess_file = self._make_claude_fixture(base)
            with CanonicalStore(":memory:", enable_fts=False, check_same_thread=False) as store:
                state = VisualizerState(
                    store=store,
                    base_policy=AuditPolicy(),
                    harness="claude",
                    custom_dirs=[sess_file.parent],
                )
                try:
                    server = create_server(state, host="127.0.0.1", port=0)
                except PermissionError:
                    self.skipTest("Loopback port binding blocked in sandbox")
                port = server.server_port
                t = threading.Thread(target=server.serve_forever, daemon=True)
                t.start()
                try:
                    with urlopen(f"http://127.0.0.1:{port}/") as r:
                        self.assertEqual(r.status, 200)
                        self.assertIn(b"turnwatch", r.read())

                    with urlopen(f"http://127.0.0.1:{port}/api/presets") as r:
                        presets = json.loads(r.read())
                        self.assertIn("package-managers", presets["domain_presets"])

                    with urlopen(f"http://127.0.0.1:{port}/api/sessions") as r:
                        sess_data = json.loads(r.read())
                        self.assertEqual(len(sess_data["sessions"]), 1)

                    with urlopen(f"http://127.0.0.1:{port}/api/audit?session=claude:sess-live&last=1") as r:
                        audit_data = json.loads(r.read())
                        self.assertEqual(audit_data["schema_version"], "1.0")
                        self.assertEqual(audit_data["sessions"][0]["turns"][0]["summary"]["tool_call_count"], 1)

                    with self.assertRaises(HTTPError) as ctx:
                        urlopen(f"http://127.0.0.1:{port}/api/unknown")
                    self.assertEqual(ctx.exception.code, 404)
                finally:
                    server.shutdown()
                    server.server_close()
                    t.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
