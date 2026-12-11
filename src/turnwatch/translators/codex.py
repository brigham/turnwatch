"""Codex CLI rollout JSONL session translator."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any

from turnwatch.models import (
    AssistantMessageRecord,
    SessionRecord,
    SourceCandidate,
    SourceRecord,
    ToolCallRecord,
    ToolStatus,
    TurnRecord,
    UsageEventRecord,
)
from turnwatch.store.db import CanonicalStore
from turnwatch.translators.facts import cap_output, categorize_tool, extract_facts, summarize_args
from turnwatch.translators.tracking import SchemaTracker, ignore, ignore_all, parse_json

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
        *,
        include_outputs: bool = False,
        include_thinking: bool = False,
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

        if offset > 0:
            turn_index, tool_seq = store.get_session_counters(session_id)
            msg_seq = store.get_assistant_message_seq(session_id)
        else:
            turn_index, tool_seq, msg_seq = 0, 0, 0
        current_turn_id: str | None = (
            f"{session_id}:turn:{turn_index}" if turn_index > 0 else None
        )

        existing_session = store.get_session(session_id)
        session_cwd: str | None = existing_session.cwd if existing_session else None
        session_branch: str | None = existing_session.git_branch if existing_session else None
        session_model: str | None = existing_session.model if existing_session else None
        session_perm_mode: str | None = (
            existing_session.permission_mode if existing_session else None
        )
        parent_session_id: str | None = existing_session.parent_session_id if existing_session else None
        started_at: str | None = existing_session.started_at if existing_session else None
        updated_at: str | None = existing_session.updated_at if existing_session else None

        batch_call_ids: dict[str, list[str]] = {}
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
                    permission_mode=session_perm_mode,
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
                        ap = payload.get("approval_policy")
                        if isinstance(ap, str) and ap:
                            session_perm_mode = ap
                        elif isinstance(ap, dict):
                            session_perm_mode = json.dumps(ap, sort_keys=True)
                            ignore_all("Codex structured approval_policy", ap)
                        ignore(
                            "Codex turn_context sandbox/permission configuration",
                            payload,
                            "active_permission_profile",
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

                elif rec_type == "token_usage_record":
                    if isinstance(payload, dict):
                        usage = payload.get("usage")
                        resp_id = payload.get("response_id") or f"ord-{rec.get('ordinal') or tool_seq}"
                        if isinstance(usage, dict):
                            store.upsert_usage_event(
                                UsageEventRecord(
                                    id=f"{session_id}:usage:{resp_id}",
                                    session_id=session_id,
                                    turn_id=current_turn_id,
                                    input_tokens=int(usage.get("input_tokens") or 0),
                                    output_tokens=int(usage.get("output_tokens") or 0),
                                    cache_read_tokens=int(usage.get("cached_input_tokens") or 0),
                                    cache_write_tokens=int(usage.get("cache_write_input_tokens") or 0),
                                    reasoning_tokens=int(usage.get("reasoning_output_tokens") or 0),
                                )
                            )
                            ignore("Codex usage total_tokens derived sum", usage, "total_tokens")
                        ignore(
                            "Codex token_usage_record aggregate/routing fields",
                            payload,
                            "model",
                            "root_turn_id",
                            "session_id",
                            "thread_id",
                            "thread_token_usage",
                            "turn_id",
                            "turn_token_usage",
                        )

                elif rec_type == "world_state":
                    ignore_all("Codex world_state snapshot", payload)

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
                        elif role == "assistant":
                            text = _extract_codex_text(content)
                            phase = payload.get("phase")
                            if text.strip():
                                msg_seq += 1
                                store.upsert_assistant_message(
                                    AssistantMessageRecord(
                                        id=f"{session_id}:msg:{msg_seq}",
                                        session_id=session_id,
                                        turn_id=current_turn_id,
                                        seq=msg_seq,
                                        after_tool_seq=tool_seq,
                                        native_id=str(payload.get("id")) if payload.get("id") else None,
                                        phase=str(phase) if isinstance(phase, str) and phase else None,
                                        text=text.strip(),
                                        created_at=ts if isinstance(ts, str) else None,
                                    )
                                )
                        else:
                            ignore_all("Non-user/non-assistant response_item message content", content)

                    elif ptype in ("function_call", "custom_tool_call"):
                        t_name = str(payload.get("name") or "")
                        call_id_raw = payload.get("call_id")
                        raw_args = (
                            payload.get("arguments")
                            if ptype == "function_call"
                            else payload.get("input")
                        )
                        ignore_all("Parsed tool arguments preserved in args_json", raw_args)

                        # Unwrap Codex JS-multiplexed `exec` calls (`tools.exec_command(...)`,
                        # `tools.apply_patch(...)`, `tools.web__run(...)`, etc.)
                        unwrapped: list[tuple[str, dict[str, Any]]] = []
                        if ptype == "custom_tool_call" and t_name == "exec" and isinstance(raw_args, str):
                            unwrapped = _unwrap_codex_exec_js(raw_args)
                        if not unwrapped:
                            unwrapped = [(t_name, _parse_codex_args(t_name, raw_args))]

                        for sub_idx, (inner_name, args_dict) in enumerate(unwrapped):
                            tool_seq += 1
                            base_native = str(call_id_raw) if call_id_raw else str(tool_seq)
                            native_call_id = (
                                base_native if len(unwrapped) == 1 else f"{base_native}:{sub_idx}"
                            )
                            if len(unwrapped) > 1 and call_id_raw:
                                batch_call_ids.setdefault(str(call_id_raw), []).append(native_call_id)
                            call_id = f"{session_id}:call:{native_call_id}"
                            category, is_known = categorize_tool(inner_name)
                            if inner_name == "web__run" and args_dict.get("urls") and not args_dict.get("queries"):
                                category = "web_fetch"
                            if tracker is not None and not is_known and not inner_name.startswith("mcp__"):
                                tracker.record_unknown("tool_name", inner_name)

                            sandboxed: bool | None = None
                            perm_decision: str | None = None
                            perm_reason: str | None = None
                            if category == "shell":
                                sp = str(args_dict.get("sandbox_permissions") or "").lower()
                                if sp == "require_escalated":
                                    sandboxed = False
                                    perm_decision = "escalated"
                                    just = args_dict.get("justification")
                                    perm_reason = str(just) if isinstance(just, str) and just else None
                                elif inner_name in ("exec_command", "exec"):
                                    sandboxed = True

                            store.upsert_tool_call(
                                ToolCallRecord(
                                    id=call_id,
                                    session_id=session_id,
                                    turn_id=current_turn_id,
                                    seq=tool_seq,
                                    native_id=native_call_id,
                                    tool_name=inner_name,
                                    category=category,
                                    args_json=json.dumps(args_dict, ensure_ascii=False, sort_keys=True),
                                    args_summary=summarize_args(inner_name, category, args_dict),
                                    status="pending",
                                    sandboxed=sandboxed,
                                    permission_decision=perm_decision,
                                    permission_reason=perm_reason,
                                    started_at=ts if isinstance(ts, str) else None,
                                )
                            )
                            files, nets = extract_facts(
                                tool_call_id=call_id,
                                session_id=session_id,
                                turn_id=current_turn_id,
                                tool_name=inner_name,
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
                        out_text = cap_output(output) if include_outputs else None
                        ignore_all("Raw tool output stored only when include_outputs=True", output)
                        if isinstance(call_id_raw, str) and call_id_raw:
                            status: ToolStatus = _infer_output_status(output)
                            for nid in batch_call_ids.get(call_id_raw, [call_id_raw]):
                                store.update_tool_call_result(
                                    session_id,
                                    nid,
                                    status=status,
                                    output_text=out_text,
                                    ended_at=ts if isinstance(ts, str) else None,
                                )

                    elif ptype == "reasoning":
                        if include_thinking:
                            summary = payload.get("summary")
                            th_txt = cap_output(_extract_codex_text(summary), max_chars=32_768)
                            if th_txt and th_txt.strip():
                                msg_seq += 1
                                store.upsert_assistant_message(
                                    AssistantMessageRecord(
                                        id=f"{session_id}:msg:{msg_seq}",
                                        session_id=session_id,
                                        turn_id=current_turn_id,
                                        seq=msg_seq,
                                        after_tool_seq=tool_seq,
                                        kind="thinking",
                                        native_id=str(payload.get("id")) if payload.get("id") else None,
                                        text=th_txt.strip(),
                                        created_at=ts if isinstance(ts, str) else None,
                                    )
                                )
                        ignore_all("Codex reasoning payload (encrypted_content/summary)", payload)

                    elif ptype == "additional_tools":
                        ignore_all("Codex tool-declaration response_item", payload)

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
                    permission_mode=session_perm_mode,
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


_TOOLS_CALL_RE = re.compile(r"\btools\.([A-Za-z0-9_]+)\s*\(")
_JS_KEY_RE = re.compile(r'(?P<key>[A-Za-z_][A-Za-z0-9_]*|"[A-Za-z_][A-Za-z0-9_]*")\s*:\s*')


def _unwrap_codex_exec_js(raw: str) -> list[tuple[str, dict[str, Any]]]:
    """Deterministically extract `tools.<name>(...)` calls from Codex's JS `exec` wrapper."""
    results: list[tuple[str, dict[str, Any]]] = []
    pos = 0
    n = len(raw)

    while pos < n:
        m = _TOOLS_CALL_RE.search(raw, pos)
        if not m:
            break
        inner_name = m.group(1)
        arg_start = m.end()
        arg_end = _find_matching_paren(raw, arg_start - 1)
        if arg_end == -1:
            break
        arg_src = raw[arg_start:arg_end].strip()
        pos = arg_end + 1

        parsed_args = _parse_js_tool_arg(inner_name, arg_src)
        results.append((inner_name, parsed_args))

    return results


def _parse_js_tool_arg(tool_name: str, arg_src: str) -> dict[str, Any]:
    if not arg_src:
        return {}
    # Single JS string literal argument (e.g., tools.apply_patch(`*** Begin Patch...`))
    if arg_src[0] in ('"', "'", "`"):
        val, _ = _read_js_string(arg_src, 0)
        if val is not None:
            if tool_name == "apply_patch":
                return {"patch": val}
            return {"input": val}

    # JS object literal: extract key-value fields deterministically
    if tool_name == "exec_command":
        cmd = _extract_js_string_field(arg_src, "cmd") or _extract_js_string_field(arg_src, "command")
        out: dict[str, Any] = {}
        if cmd is not None:
            out["cmd"] = cmd
        sp = _extract_js_string_field(arg_src, "sandbox_permissions")
        if sp is not None:
            out["sandbox_permissions"] = sp
        just = _extract_js_string_field(arg_src, "justification")
        if just is not None:
            out["justification"] = just
        wd = _extract_js_string_field(arg_src, "workdir") or _extract_js_string_field(arg_src, "working_directory")
        if wd is not None:
            out["workdir"] = wd
        return out or {"raw": arg_src}

    if tool_name == "web__run":
        queries = _extract_all_js_string_fields(arg_src, "q")
        refs = _extract_all_js_string_fields(arg_src, "ref_id")
        urls = [r for r in refs if r.startswith(("http://", "https://"))]
        urls.extend(u for u in _extract_all_js_string_fields(arg_src, "url") if u.startswith(("http://", "https://")))
        out = {}
        if queries:
            out["queries"] = list(dict.fromkeys(queries))
        if urls:
            out["urls"] = list(dict.fromkeys(urls))
        if not out:
            out["raw"] = arg_src
        return out

    if tool_name == "write_stdin":
        chars = _extract_js_string_field(arg_src, "chars")
        return {"chars": chars} if chars is not None else {"raw": arg_src}

    # Fallback: try JSON or return raw
    if arg_src.startswith("{"):
        try:
            obj = json.loads(arg_src)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return {"raw": arg_src}


def _find_matching_paren(text: str, open_idx: int) -> int:
    """Find matching `)` for `(` at `open_idx`, skipping JS string literals."""
    depth = 0
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in ('"', "'", "`"):
            _, end_i = _read_js_string(text, i)
            if end_i == -1:
                return -1
            i = end_i
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _read_js_string(text: str, start: int) -> tuple[str | None, int]:
    """Read a JS `"..."`, `'...'`, or `` `...` `` string literal starting at `start`."""
    quote = text[start]
    i = start + 1
    n = len(text)
    chars: list[str] = []
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            escapes = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"', "'": "'", "`": "`"}
            chars.append(escapes.get(nxt, nxt))
            i += 2
            continue
        if ch == quote:
            return "".join(chars), i + 1
        chars.append(ch)
        i += 1
    return None, -1


def _extract_js_string_field(text: str, field_name: str) -> str | None:
    vals = _extract_all_js_string_fields(text, field_name)
    return vals[0] if vals else None


def _extract_all_js_string_fields(text: str, field_name: str) -> list[str]:
    """Scan JS object text for `field_name: <string literal>` outside of other string literals."""
    found: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in ('"', "'", "`"):
            # Could be a quoted property key like `"q": "..."`
            val, end_i = _read_js_string(text, i)
            if end_i == -1:
                break
            j = end_i
            while j < n and text[j].isspace():
                j += 1
            if val == field_name and j < n and text[j] == ":":
                j += 1
                while j < n and text[j].isspace():
                    j += 1
                if j < n and text[j] in ('"', "'", "`"):
                    sval, s_end = _read_js_string(text, j)
                    if sval is not None:
                        found.append(sval)
                        i = s_end
                        continue
            i = end_i
            continue

        if ch.isalpha() or ch == "_":
            start = i
            while i < n and (text[i].isalnum() or text[i] == "_"):
                i += 1
            ident = text[start:i]
            j = i
            while j < n and text[j].isspace():
                j += 1
            if ident == field_name and j < n and text[j] == ":":
                j += 1
                while j < n and text[j].isspace():
                    j += 1
                if j < n and text[j] in ('"', "'", "`"):
                    sval, s_end = _read_js_string(text, j)
                    if sval is not None:
                        found.append(sval)
                        i = s_end
                        continue
            continue

        i += 1
    return found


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
                ignore("Codex message content block metadata", item, "type", "annotations", "logprobs")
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
