"""Codex CLI rollout JSONL session translator."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any

from agent_analyzer.models import (
    SessionRecord,
    SourceCandidate,
    SourceRecord,
    ToolCallRecord,
    ToolStatus,
    TurnRecord,
)
from agent_analyzer.store.db import CanonicalStore
from agent_analyzer.translators.facts import categorize_tool, extract_facts, summarize_args
from agent_analyzer.translators.tracking import SchemaTracker, ignore, ignore_all, parse_json

_IGNORED_EVENT_MSG_TYPES: dict[str, str] = {
    "token_count": "Token usage and rate limit telemetry",
    "agent_reasoning": "Model reasoning stream event",
    "agent_message": "Duplicate of assistant response_item message",
    "item_completed": "Streaming item completion telemetry",
    "task_started": "Turn lifecycle start marker",
    "thread_settings_applied": "Thread settings snapshot",
    "turn_aborted": "Turn cancellation marker",
    "exec_command_begin": "Streaming shell output begin",
    "exec_command_output_delta": "Streaming shell output chunk",
    "exec_command_end": "Streaming shell output end",
    "patch_apply_begin": "Streaming patch begin",
    "patch_apply_end": "Streaming patch end",
}

_SYNTHETIC_USER_PREFIXES = (
    "<environment_context>",
    "<permissions instructions>",
    "# AGENTS.md instructions",
    "<INSTRUCTIONS>",
)


class CodexTranslator:
    """Translator for Codex CLI `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` logs."""

    name = "codex"

    def discover(
        self,
        custom_dirs: Sequence[Path] = (),
        env: Mapping[str, str] | None = None,
    ) -> list[SourceCandidate]:
        env_map = env if env is not None else os.environ
        candidates: list[SourceCandidate] = []
        seen: set[str] = set()

        if custom_dirs:
            search_paths = [Path(p).expanduser() for p in custom_dirs]
        else:
            base = Path(env_map.get("CODEX_HOME") or "~/.codex").expanduser()
            sessions_dir = base / "sessions"
            search_paths = [sessions_dir] if sessions_dir.is_dir() else []

        for root in search_paths:
            if root.is_file() and root.suffix == ".jsonl":
                self._add_candidate(root, candidates, seen)
                continue
            if not root.is_dir():
                continue
            for path in root.rglob("rollout-*.jsonl"):
                self._add_candidate(path, candidates, seen)
            if custom_dirs:
                # Also accept arbitrary .jsonl files in user-specified dirs
                for path in root.rglob("*.jsonl"):
                    self._add_candidate(path, candidates, seen)

        candidates.sort(key=lambda c: c.mtime_ns, reverse=True)
        return candidates

    def _add_candidate(
        self,
        path: Path,
        out: list[SourceCandidate],
        seen: set[str],
    ) -> None:
        try:
            real = os.path.realpath(path)
            st = os.stat(real)
        except OSError:
            return
        if real in seen:
            return
        seen.add(real)
        out.append(
            SourceCandidate(
                harness=self.name,
                uri=real,
                native_id=path.stem,
                mtime_ns=st.st_mtime_ns,
                file_size=st.st_size,
            )
        )

    def ingest(
        self,
        candidate: SourceCandidate,
        store: CanonicalStore,
        tracker: SchemaTracker | None = None,
    ) -> list[str]:
        uri = candidate.uri
        try:
            st = os.stat(uri)
        except OSError:
            return []

        source_id = f"{self.name}:{uri}"
        existing_src = store.get_source(self.name, uri)
        offset = 0
        if existing_src is not None:
            if existing_src.mtime_ns == st.st_mtime_ns and existing_src.file_size == st.st_size:
                native_id = existing_src.native_id or Path(uri).stem
                return [f"{self.name}:{native_id}"]
            try:
                prev_offset = int(existing_src.cursor_value)
            except ValueError:
                prev_offset = 0
            if 0 <= prev_offset <= st.st_size:
                offset = prev_offset

        with open(uri, "rb") as fh:
            fh.seek(offset)
            raw_chunk = fh.read()

        last_nl = raw_chunk.rfind(b"\n")
        if last_nl == -1:
            if existing_src and existing_src.native_id:
                return [f"{self.name}:{existing_src.native_id}"]
            return []

        complete_bytes = raw_chunk[: last_nl + 1]
        new_offset = offset + len(complete_bytes)

        native_session_id = (
            existing_src.native_id if existing_src and existing_src.native_id else Path(uri).stem
        )
        session_id = f"{self.name}:{native_session_id}"

        turn_index, tool_seq = store.get_session_counters(session_id)
        current_turn_id: str | None = (
            f"{session_id}:turn:{turn_index}" if turn_index > 0 else None
        )

        existing_session = store.get_session(session_id)
        session_cwd: str | None = existing_session.cwd if existing_session else None
        session_branch: str | None = existing_session.git_branch if existing_session else None
        session_model: str | None = existing_session.model if existing_session else None
        parent_session_id: str | None = existing_session.parent_session_id if existing_session else None
        started_at: str | None = existing_session.started_at if existing_session else None
        updated_at: str | None = existing_session.updated_at if existing_session else None

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        with store.transaction():
            store.upsert_source(
                SourceRecord(
                    id=source_id,
                    harness=self.name,
                    uri=uri,
                    native_id=native_session_id,
                    cursor_type="byte_offset",
                    cursor_value=str(new_offset),
                    file_size=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                    last_ingested_at=now_iso,
                )
            )
            store.upsert_session(
                SessionRecord(
                    id=session_id,
                    harness=self.name,
                    native_id=native_session_id,
                    source_id=source_id,
                    root_session_id=parent_session_id or session_id,
                    parent_session_id=parent_session_id,
                    agent_role="subagent" if parent_session_id else "main",
                    cwd=session_cwd,
                    git_branch=session_branch,
                    model=session_model,
                    started_at=started_at,
                    updated_at=updated_at,
                )
            )

            for raw_line in complete_bytes.splitlines():
                if not raw_line.strip():
                    continue
                try:
                    rec = parse_json(raw_line.decode("utf-8", errors="replace"), tracker)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue

                rec_type = rec.get("type")
                ts = rec.get("timestamp")
                if isinstance(ts, str) and ts:
                    if started_at is None:
                        started_at = ts
                    updated_at = ts

                ignore("Codex top-level envelope metadata", rec, "ordinal", "metadata")
                payload = rec.get("payload")

                if rec_type == "session_meta":
                    if isinstance(payload, dict):
                        cwd = payload.get("cwd")
                        if isinstance(cwd, str) and cwd:
                            session_cwd = cwd
                        git_info = payload.get("git")
                        if isinstance(git_info, dict):
                            branch = git_info.get("branch")
                            if isinstance(branch, str) and branch:
                                session_branch = branch
                            ignore(
                                "Git metadata beyond branch",
                                git_info,
                                "commit_hash",
                                "repository_url",
                            )
                        parent_tid = payload.get("parent_thread_id")
                        if isinstance(parent_tid, str) and parent_tid:
                            parent_session_id = f"{self.name}:{parent_tid}"
                        ignore(
                            "Codex session_meta configuration/identity fields",
                            payload,
                            "account_scoped",
                            "base_instructions",
                            "cli_version",
                            "context_window",
                            "creator_account_id",
                            "creator_user_id",
                            "history_mode",
                            "id",
                            "model_provider",
                            "multi_agent_version",
                            "originator",
                            "runtime_workspace_roots",
                            "session_id",
                            "source",
                            "thread_source",
                            "timestamp",
                        )

                elif rec_type == "turn_context":
                    if isinstance(payload, dict):
                        cwd = payload.get("cwd")
                        if isinstance(cwd, str) and cwd:
                            session_cwd = cwd
                        model = payload.get("model")
                        if isinstance(model, str) and model:
                            session_model = model
                        ignore(
                            "Codex turn_context sandbox/permission configuration",
                            payload,
                            "active_permission_profile",
                            "approval_policy",
                            "approvals_reviewer",
                            "comp_hash",
                            "cyber_access_program",
                            "disabled_plugin_ids",
                            "effort",
                            "file_system_sandbox_policy",
                            "multi_agent_version",
                            "permission_profile",
                            "realtime_active",
                            "root_turn_id",
                            "sandbox_policy",
                            "summary",
                            "turn_id",
                        )

                elif rec_type in ("token_usage_record", "world_state"):
                    ignore_all("Codex telemetry/world_state snapshot", payload)

                elif rec_type == "event_msg":
                    if isinstance(payload, dict):
                        ptype = payload.get("type")
                        if ptype == "task_complete":
                            comp_at = payload.get("completed_at") or ts
                            if current_turn_id and isinstance(comp_at, str):
                                store.upsert_turn(
                                    TurnRecord(
                                        id=current_turn_id,
                                        session_id=session_id,
                                        turn_index=turn_index,
                                        ended_at=comp_at,
                                    )
                                )
                            ignore(
                                "Codex task_complete timing/summary metadata",
                                payload,
                                "duration_ms",
                                "last_agent_message",
                                "root_turn_id",
                                "started_at",
                                "time_to_first_token_ms",
                                "turn_id",
                            )
                        elif ptype == "user_message":
                            msg_text = payload.get("message")
                            if isinstance(msg_text, str) and msg_text.strip() and not _is_synthetic_prompt(msg_text):
                                turn_index += 1
                                current_turn_id = f"{session_id}:turn:{turn_index}"
                                store.upsert_turn(
                                    TurnRecord(
                                        id=current_turn_id,
                                        session_id=session_id,
                                        turn_index=turn_index,
                                        prompt_text=msg_text,
                                        started_at=ts if isinstance(ts, str) else None,
                                        ended_at=ts if isinstance(ts, str) else None,
                                    )
                                )
                            ignore("Codex user_message auxiliary fields", payload, "images", "local_images", "kind")
                        elif ptype in _IGNORED_EVENT_MSG_TYPES:
                            ignore_all("Codex streaming/lifecycle event", payload)
                        else:
                            if tracker is not None and isinstance(ptype, str):
                                tracker.record_unknown("event_msg.type", ptype)
                            ignore_all("Unhandled event_msg type already reported", payload)

                elif rec_type == "response_item":
                    if not isinstance(payload, dict):
                        continue
                    ptype = payload.get("type")
                    ignore(
                        "Codex response_item envelope metadata",
                        payload,
                        "id",
                        "internal_chat_message_metadata_passthrough",
                        "phase",
                        "status",
                        "namespace",
                    )

                    if ptype == "message":
                        role = payload.get("role")
                        content = payload.get("content")
                        if role == "user":
                            text = _extract_codex_text(content)
                            if text.strip() and not _is_synthetic_prompt(text):
                                turn_index += 1
                                current_turn_id = f"{session_id}:turn:{turn_index}"
                                store.upsert_turn(
                                    TurnRecord(
                                        id=current_turn_id,
                                        session_id=session_id,
                                        turn_index=turn_index,
                                        prompt_text=text,
                                        started_at=ts if isinstance(ts, str) else None,
                                        ended_at=ts if isinstance(ts, str) else None,
                                    )
                                )
                        else:
                            ignore_all("Non-user response_item message content", content)

                    elif ptype in ("function_call", "custom_tool_call"):
                        t_name = str(payload.get("name") or "")
                        call_id_raw = payload.get("call_id")
                        raw_args = (
                            payload.get("arguments")
                            if ptype == "function_call"
                            else payload.get("input")
                        )
                        args_dict = _parse_codex_args(t_name, raw_args)
                        ignore_all("Parsed tool arguments preserved in args_json", raw_args)

                        tool_seq += 1
                        native_call_id = str(call_id_raw) if call_id_raw else str(tool_seq)
                        call_id = f"{session_id}:call:{native_call_id}"
                        category, is_known = categorize_tool(t_name)
                        if tracker is not None and not is_known and not t_name.startswith("mcp__"):
                            tracker.record_unknown("tool_name", t_name)

                        store.upsert_tool_call(
                            ToolCallRecord(
                                id=call_id,
                                session_id=session_id,
                                turn_id=current_turn_id,
                                seq=tool_seq,
                                native_id=native_call_id,
                                tool_name=t_name,
                                category=category,
                                args_json=json.dumps(args_dict, ensure_ascii=False, sort_keys=True),
                                args_summary=summarize_args(t_name, category, args_dict),
                                status="pending",
                                started_at=ts if isinstance(ts, str) else None,
                            )
                        )
                        files, nets = extract_facts(
                            tool_call_id=call_id,
                            session_id=session_id,
                            turn_id=current_turn_id,
                            tool_name=t_name,
                            category=category,
                            args=args_dict,
                            cwd=session_cwd,
                        )
                        for fa in files:
                            store.upsert_file_access(fa)
                        for na in nets:
                            store.upsert_network_access(na)

                    elif ptype == "local_shell_call":
                        call_id_raw = payload.get("call_id")
                        action = payload.get("action")
                        args_dict: dict[str, Any] = {}
                        if isinstance(action, dict):
                            cmd = action.get("command")
                            if isinstance(cmd, list):
                                args_dict["command"] = " ".join(str(x) for x in cmd)
                            elif isinstance(cmd, str):
                                args_dict["command"] = cmd
                            if action.get("working_directory"):
                                args_dict["working_directory"] = action.get("working_directory")
                            ignore(
                                "local_shell_call action execution options",
                                action,
                                "type",
                                "timeout_ms",
                                "env",
                                "user",
                            )

                        tool_seq += 1
                        native_call_id = str(call_id_raw) if call_id_raw else str(tool_seq)
                        call_id = f"{session_id}:call:{native_call_id}"
                        store.upsert_tool_call(
                            ToolCallRecord(
                                id=call_id,
                                session_id=session_id,
                                turn_id=current_turn_id,
                                seq=tool_seq,
                                native_id=native_call_id,
                                tool_name="local_shell_call",
                                category="shell",
                                args_json=json.dumps(args_dict, ensure_ascii=False, sort_keys=True),
                                args_summary=summarize_args("local_shell_call", "shell", args_dict),
                                status="pending",
                                started_at=ts if isinstance(ts, str) else None,
                            )
                        )

                    elif ptype == "web_search_call":
                        call_id_raw = payload.get("call_id") or payload.get("id")
                        action = payload.get("action")
                        query = ""
                        if isinstance(action, dict):
                            q = action.get("query")
                            if isinstance(q, str):
                                query = q
                            ignore("web_search_call action type field", action, "type")
                        args_dict = {"query": query} if query else {}

                        tool_seq += 1
                        native_call_id = str(call_id_raw) if call_id_raw else str(tool_seq)
                        call_id = f"{session_id}:call:{native_call_id}"
                        store.upsert_tool_call(
                            ToolCallRecord(
                                id=call_id,
                                session_id=session_id,
                                turn_id=current_turn_id,
                                seq=tool_seq,
                                native_id=native_call_id,
                                tool_name="web_search",
                                category="web_search",
                                args_json=json.dumps(args_dict, ensure_ascii=False, sort_keys=True),
                                args_summary=summarize_args("web_search", "web_search", args_dict),
                                status="ok",
                                started_at=ts if isinstance(ts, str) else None,
                            )
                        )
                        _, nets = extract_facts(
                            tool_call_id=call_id,
                            session_id=session_id,
                            turn_id=current_turn_id,
                            tool_name="web_search",
                            category="web_search",
                            args=args_dict,
                            cwd=session_cwd,
                        )
                        for na in nets:
                            store.upsert_network_access(na)

                    elif ptype in ("function_call_output", "custom_tool_call_output"):
                        call_id_raw = payload.get("call_id")
                        output = payload.get("output")
                        ignore_all("Raw tool output not stored in canonical DB", output)
                        if isinstance(call_id_raw, str) and call_id_raw:
                            status: ToolStatus = _infer_output_status(output)
                            store.update_tool_call_result(
                                session_id,
                                call_id_raw,
                                status=status,
                                ended_at=ts if isinstance(ts, str) else None,
                            )

                    elif ptype in ("reasoning", "additional_tools"):
                        ignore_all("Codex reasoning/tool-declaration response_item", payload)

                    else:
                        if tracker is not None and isinstance(ptype, str):
                            tracker.record_unknown("response_item.type", ptype)
                        ignore_all("Unhandled response_item type already reported", payload)

                else:
                    if tracker is not None and isinstance(rec_type, str):
                        tracker.record_unknown("record_type", rec_type)
                    ignore_all("Unknown Codex record type already reported", rec)

                if tracker is not None:
                    tracker.collect(rec, str(rec_type or "unknown"))

            store.upsert_session(
                SessionRecord(
                    id=session_id,
                    harness=self.name,
                    native_id=native_session_id,
                    source_id=source_id,
                    root_session_id=parent_session_id or session_id,
                    parent_session_id=parent_session_id,
                    agent_role="subagent" if parent_session_id else "main",
                    cwd=session_cwd,
                    git_branch=session_branch,
                    model=session_model,
                    started_at=started_at,
                    updated_at=updated_at,
                )
            )

        return [session_id]


def _parse_codex_args(tool_name: str, raw: Any) -> dict[str, Any]:
    """Unwrap Codex's JSON-encoded string arguments or raw string inputs (e.g. apply_patch, exec)."""
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
        key = tool_name.strip().lower()
        if key == "apply_patch":
            return {"patch": raw}
        if key in ("exec", "shell", "exec_command", "local_shell_call"):
            return {"command": raw}
        return {"input": raw}
    return {}


def _extract_codex_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
                ignore("Codex message content block type", item, "type")
        return "\n".join(parts)
    return ""


def _is_synthetic_prompt(text: str) -> bool:
    stripped = text.lstrip()
    return any(stripped.startswith(prefix) for prefix in _SYNTHETIC_USER_PREFIXES)


def _infer_output_status(output: Any) -> ToolStatus:
    if isinstance(output, str):
        lower = output[:200].lower()
        if '"exit_code": 0' in lower or "exit code: 0" in lower:
            return "ok"
        if '"exit_code":' in lower and '"exit_code": 0' not in lower:
            return "error"
        if lower.startswith("error:") or "traceback (most recent call last)" in lower:
            return "error"
    return "ok"
