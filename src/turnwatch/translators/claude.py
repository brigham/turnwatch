"""Claude Code JSONL session & subagent translator."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import os
from pathlib import Path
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

# Known non-conversational Claude Code JSONL record types intentionally skipped
_IGNORED_RECORD_TYPES: dict[str, str] = {
    "ai-title": "UI session title update (handled separately when present)",
    "api-request": "Low-level HTTP request telemetry",
    "api-request-blob": "Low-level HTTP request payload telemetry",
    "api-request-route": "Low-level API routing telemetry",
    "api-request-shape": "Low-level API shape telemetry",
    "atis-latch": "Internal Claude Code telemetry latch",
    "attachment": "Internal context attachment metadata",
    "data-flow-records": "Internal data-flow telemetry",
    "file-history-delta": "Internal file-history snapshot delta",
    "file-history-snapshot": "Internal file-history snapshot",
    "last-prompt": "Duplicate summary of last prompt",
    "mode": "UI mode transition",
    "permission-mode": "Permission mode state marker",
    "progress": "Streaming progress event",
    "queue-operation": "Internal message queue state",
    "session-owner": "Internal session ownership marker",
    "summary": "Compaction summary metadata",
    "system": "System/hook status event",
    "tools-used": "Aggregate tool-list telemetry",
}


class ClaudeTranslator:
    """Translator for Claude Code `~/.claude/projects/<encoded>/<uuid>.jsonl` logs."""

    name = "claude"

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
            base = Path(env_map.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()
            projects_dir = base / "projects"
            search_paths = [projects_dir] if projects_dir.is_dir() else []

        for root in search_paths:
            if root.is_file() and root.suffix == ".jsonl":
                self._add_candidate(root, candidates, seen)
                continue
            if not root.is_dir():
                continue
            for path in root.rglob("*.jsonl"):
                # Skip subagent files during top-level discovery; they attach via related_uris
                if path.parent.name == "subagents" and path.name.startswith("agent-"):
                    continue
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

        native_id = path.stem
        subagent_dir = path.parent / native_id / "subagents"
        related: list[str] = []
        latest_mtime = st.st_mtime_ns
        if subagent_dir.is_dir():
            for sub in sorted(subagent_dir.glob("agent-*.jsonl")):
                try:
                    sub_real = os.path.realpath(sub)
                    sub_st = os.stat(sub_real)
                except OSError:
                    continue
                related.append(sub_real)
                if sub_st.st_mtime_ns > latest_mtime:
                    latest_mtime = sub_st.st_mtime_ns

        out.append(
            SourceCandidate(
                harness=self.name,
                uri=real,
                native_id=native_id,
                mtime_ns=latest_mtime,
                file_size=st.st_size,
                related_uris=related,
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
        """Incrementally ingest a Claude Code session JSONL and any linked subagent files."""
        affected: list[str] = []
        agent_links: dict[str, tuple[str | None, str | None]] = {}

        parent_session_id = self._ingest_file(
            uri=candidate.uri,
            store=store,
            tracker=tracker,
            include_outputs=include_outputs,
            include_thinking=include_thinking,
            parent_session_id=None,
            parent_turn_id=None,
            parent_tool_call_id=None,
            root_session_id=None,
            agent_links_out=agent_links,
        )
        if parent_session_id:
            affected.append(parent_session_id)

        for sub_uri in candidate.related_uris:
            sub_stem = Path(sub_uri).stem
            agent_id = sub_stem.removeprefix("agent-")
            parent_turn_id, parent_call_id = agent_links.get(agent_id, (None, None))
            sub_sid = self._ingest_file(
                uri=sub_uri,
                store=store,
                tracker=tracker,
                include_outputs=include_outputs,
                include_thinking=include_thinking,
                parent_session_id=parent_session_id,
                parent_turn_id=parent_turn_id,
                parent_tool_call_id=parent_call_id,
                root_session_id=parent_session_id,
                agent_links_out=None,
            )
            if sub_sid:
                affected.append(sub_sid)

        return affected

    def _ingest_file(
        self,
        *,
        uri: str,
        store: CanonicalStore,
        tracker: SchemaTracker | None,
        include_outputs: bool,
        include_thinking: bool,
        parent_session_id: str | None,
        parent_turn_id: str | None,
        parent_tool_call_id: str | None,
        root_session_id: str | None,
        agent_links_out: dict[str, tuple[str | None, str | None]] | None,
    ) -> str | None:
        try:
            st = os.stat(uri)
        except OSError:
            return None

        source_id = f"{self.name}:{uri}"
        existing_src = store.get_source(self.name, uri)
        offset = 0
        if existing_src is not None:
            if existing_src.mtime_ns == st.st_mtime_ns and existing_src.file_size == st.st_size:
                # Still return session ID so callers know the session exists
                native_id = existing_src.native_id or Path(uri).stem
                return f"{self.name}:{native_id}"
            try:
                prev_offset = int(existing_src.cursor_value)
            except ValueError:
                prev_offset = 0
            if 0 <= prev_offset <= st.st_size:
                offset = prev_offset

        path = Path(uri)
        is_subagent = parent_session_id is not None or (
            path.parent.name == "subagents" and path.name.startswith("agent-")
        )
        native_session_id = path.stem
        session_id = f"{self.name}:{native_session_id}"
        eff_root_session = root_session_id or session_id

        # Resume turn & tool_call counters only when incrementally appending (offset > 0)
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
        session_title: str | None = existing_session.title if existing_session else None
        session_perm_mode: str | None = (
            existing_session.permission_mode if existing_session else None
        )
        started_at: str | None = existing_session.started_at if existing_session else None
        updated_at: str | None = existing_session.updated_at if existing_session else None

        # Map tool_use_id -> turn_id for calls seen in this pass (for subagent linkage)
        call_turn_map: dict[str, str | None] = {}

        new_offset = offset
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        with open(uri, "rb") as fh:
            fh.seek(offset)
            raw_chunk = fh.read()

        # Only consume complete newline-terminated lines (safe for active writers)
        last_nl = raw_chunk.rfind(b"\n")
        if last_nl == -1:
            return session_id if existing_session else None

        complete_bytes = raw_chunk[: last_nl + 1]
        new_offset = offset + len(complete_bytes)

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
                    root_session_id=eff_root_session,
                    parent_session_id=parent_session_id,
                    parent_turn_id=parent_turn_id,
                    parent_tool_call_id=parent_tool_call_id,
                    agent_role="subagent" if is_subagent else "main",
                    title=session_title,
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

                cwd = rec.get("cwd")
                if isinstance(cwd, str) and cwd and session_cwd is None:
                    session_cwd = cwd

                branch = rec.get("gitBranch")
                if isinstance(branch, str) and branch:
                    session_branch = branch

                pmode = rec.get("permissionMode")
                if isinstance(pmode, str) and pmode:
                    session_perm_mode = pmode

                if rec_type == "ai-title":
                    ai_title = rec.get("aiTitle")
                    if isinstance(ai_title, str) and ai_title:
                        session_title = ai_title
                    ignore("Claude ai-title envelope fields", rec, "sessionId", "customTitle")
                    if tracker is not None:
                        tracker.collect(rec, "ai-title")
                    continue

                if rec_type in _IGNORED_RECORD_TYPES:
                    ignore_all("Non-conversational Claude Code telemetry/state record", rec)
                    continue

                # Ignore common Claude Code envelope fields that are not needed in canonical store
                ignore(
                    "Claude Code envelope/telemetry metadata not needed for turn auditing",
                    rec,
                    "parentUuid",
                    "sessionId",
                    "session_id",
                    "version",
                    "userType",
                    "entrypoint",
                    "isSidechain",
                    "agentId",
                    "promptId",
                    "dataFlowOn",
                    "rowSource",
                    "toolLimits",
                    "serverClassifierContext",
                    "serverClassifierRequest",
                    "toolResultScreened",
                    "sourceToolAssistantUUID",
                    "requestId",
                    "slug",
                    "thinkingMetadata",
                    "todos",
                    "turnOrigin",
                    "turnPosition",
                    "turnPromptId",
                    "perTurnEffort",
                    "effort",
                    "rendered",
                    "renderedBesideToolResult",
                    "renderedRole",
                    "promptSource",
                    "querySource",
                    "origin",
                    "via",
                    "madeBy",
                    "thread",
                    "v",
                    "advisorModel",
                    "apiBlockIndex",
                    "promptCacheRequested",
                    "requestRef",
                    "requestedModel",
                    "toolInputStreamMs",
                    "wireToolInputs",
                    "thinkingDisplay",
                    "thinkingDurationMs",
                    "staysIfReplyIsCut",
                )

                if rec_type == "user":
                    is_meta = bool(rec.get("isMeta"))
                    msg = rec.get("message")
                    tool_use_result = rec.get("toolUseResult")
                    rec_uuid = rec.get("uuid")
                    raw_sandboxed = rec.get("sandboxed")
                    sandboxed_val = raw_sandboxed if isinstance(raw_sandboxed, bool) else None
                    perm_dec, perm_reason = _parse_claude_permission(rec.get("permissionDecision"))

                    if isinstance(msg, dict):
                        ignore("Redundant role field on user record", msg, "role")
                        content = msg.get("content")
                    else:
                        content = None

                    tool_results = _extract_tool_results(content)
                    if tool_results:
                        # Update corresponding tool_calls with result status and capture subagent links
                        linked_agent_id: str | None = None
                        if isinstance(tool_use_result, dict):
                            aid = tool_use_result.get("agentId")
                            if isinstance(aid, str) and aid:
                                linked_agent_id = aid
                            ignore_all("Claude toolUseResult payload (only agentId needed)", tool_use_result)
                        elif tool_use_result is not None:
                            ignore_all("Non-dict toolUseResult payload", tool_use_result)

                        for tr in tool_results:
                            tuid = tr.get("tool_use_id")
                            is_err = bool(tr.get("is_error"))
                            raw_tr_content = tr.get("content") if (is_err or include_outputs) else None
                            err_text = _extract_text(raw_tr_content) if is_err else None
                            out_text = cap_output(_extract_text(raw_tr_content)) if include_outputs else None
                            ignore("Tool result block metadata", tr, "type", "content")
                            if isinstance(tuid, str) and tuid:
                                status: ToolStatus = "error" if is_err else "ok"
                                updated_call = store.update_tool_call_result(
                                    session_id,
                                    tuid,
                                    status=status,
                                    error_text=err_text,
                                    output_text=out_text,
                                    sandboxed=sandboxed_val,
                                    permission_decision=perm_dec,
                                    permission_reason=perm_reason,
                                    ended_at=ts if isinstance(ts, str) else None,
                                )
                                if linked_agent_id and agent_links_out is not None:
                                    c_turn = (
                                        updated_call.turn_id
                                        if updated_call
                                        else call_turn_map.get(tuid)
                                    )
                                    c_id = (
                                        updated_call.id
                                        if updated_call
                                        else f"{session_id}:call:{tuid}"
                                    )
                                    agent_links_out[linked_agent_id] = (c_turn, c_id)
                    else:
                        if tool_use_result is not None:
                            ignore_all("Unused toolUseResult on non-tool-result user record", tool_use_result)
                        prompt_text = _extract_text(content)
                        if not is_meta and prompt_text.strip():
                            turn_index += 1
                            current_turn_id = f"{session_id}:turn:{turn_index}"
                            store.upsert_turn(
                                TurnRecord(
                                    id=current_turn_id,
                                    session_id=session_id,
                                    turn_index=turn_index,
                                    native_id=rec_uuid if isinstance(rec_uuid, str) else None,
                                    prompt_text=prompt_text,
                                    started_at=ts if isinstance(ts, str) else None,
                                    ended_at=ts if isinstance(ts, str) else None,
                                )
                            )

                elif rec_type == "assistant":
                    msg = rec.get("message")
                    ignore(
                        "Assistant record envelope fields",
                        rec,
                        "uuid",
                        "isApiErrorMessage",
                        "error",
                        "sandboxed",
                        "permissionDecision",
                    )
                    if not isinstance(msg, dict):
                        if tracker is not None:
                            tracker.collect(rec, "assistant")
                        continue

                    model = msg.get("model")
                    if isinstance(model, str) and model:
                        session_model = model

                    ignore(
                        "Anthropic API response metadata not needed in canonical store",
                        msg,
                        "id",
                        "type",
                        "role",
                        "stop_reason",
                        "stop_sequence",
                        "container",
                        "context_management",
                        "diagnostics",
                        "input_transformations",
                        "stop_details",
                    )

                    usage = msg.get("usage")
                    if isinstance(usage, dict):
                        out_details = usage.get("output_tokens_details")
                        thinking_toks = (
                            int(out_details.get("thinking_tokens") or 0)
                            if isinstance(out_details, dict)
                            else 0
                        )
                        if isinstance(out_details, dict):
                            ignore_all("Anthropic output_tokens_details beyond thinking_tokens", out_details)
                        msg_native_id = str(msg.get("id") or rec.get("uuid") or f"u-{tool_seq}")
                        store.upsert_usage_event(
                            UsageEventRecord(
                                id=f"{session_id}:usage:{msg_native_id}",
                                session_id=session_id,
                                turn_id=current_turn_id,
                                input_tokens=int(usage.get("input_tokens") or 0),
                                output_tokens=int(usage.get("output_tokens") or 0),
                                cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
                                cache_write_tokens=int(usage.get("cache_creation_input_tokens") or 0),
                                reasoning_tokens=thinking_toks,
                            )
                        )
                        ignore_all("Anthropic usage breakdown telemetry beyond token counts", usage)

                    content = msg.get("content")
                    if isinstance(content, list):
                        for block in content:
                            if not isinstance(block, dict):
                                continue
                            btype = block.get("type")
                            if btype == "text":
                                txt = block.get("text")
                                if isinstance(txt, str) and txt.strip():
                                    msg_seq += 1
                                    store.upsert_assistant_message(
                                        AssistantMessageRecord(
                                            id=f"{session_id}:msg:{msg_seq}",
                                            session_id=session_id,
                                            turn_id=current_turn_id,
                                            seq=msg_seq,
                                            after_tool_seq=tool_seq,
                                            native_id=str(msg.get("id")) if msg.get("id") else None,
                                            text=txt.strip(),
                                            created_at=ts if isinstance(ts, str) else None,
                                        )
                                    )
                                ignore("Claude text block metadata", block, "citations")
                                continue
                            if btype == "thinking":
                                if include_thinking:
                                    th_txt = cap_output(block.get("thinking"), max_chars=32_768)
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
                                                native_id=str(msg.get("id")) if msg.get("id") else None,
                                                text=th_txt.strip(),
                                                created_at=ts if isinstance(ts, str) else None,
                                            )
                                        )
                                ignore_all("Claude thinking block metadata/signature", block)
                                continue
                            if btype != "tool_use":
                                ignore_all("Non-tool assistant content block (thinking/etc.)", block)
                                continue

                            t_name = str(block.get("name") or "")
                            t_id = block.get("id")
                            t_input = block.get("input")
                            ignore("Claude tool_use block metadata", block, "caller")

                            args_dict = t_input if isinstance(t_input, dict) else {}
                            # Raw tool input is preserved verbatim in args_json
                            ignore_all("Tool input preserved losslessly in args_json", t_input)

                            tool_seq += 1
                            native_call_id = str(t_id) if t_id else str(tool_seq)
                            call_id = f"{session_id}:call:{native_call_id}"
                            category, is_known = categorize_tool(t_name)
                            if tracker is not None and not is_known and not t_name.startswith("mcp__"):
                                tracker.record_unknown("tool_name", t_name)

                            call_rec = ToolCallRecord(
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
                            store.upsert_tool_call(call_rec)
                            call_turn_map[native_call_id] = current_turn_id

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

                    if current_turn_id and isinstance(ts, str):
                        store.upsert_turn(
                            TurnRecord(
                                id=current_turn_id,
                                session_id=session_id,
                                turn_index=turn_index,
                                ended_at=ts,
                            )
                        )
                else:
                    if tracker is not None and isinstance(rec_type, str):
                        tracker.record_unknown("record_type", rec_type)
                    ignore_all("Unknown record type already reported", rec)

                if tracker is not None:
                    tracker.collect(rec, str(rec_type or "unknown"))

            # Persist updated session metadata (cwd, branch, model, title, timestamps)
            store.upsert_session(
                SessionRecord(
                    id=session_id,
                    harness=self.name,
                    native_id=native_session_id,
                    source_id=source_id,
                    root_session_id=eff_root_session,
                    parent_session_id=parent_session_id,
                    parent_turn_id=parent_turn_id,
                    parent_tool_call_id=parent_tool_call_id,
                    agent_role="subagent" if is_subagent else "main",
                    title=session_title,
                    cwd=session_cwd,
                    git_branch=session_branch,
                    model=session_model,
                    permission_mode=session_perm_mode,
                    started_at=started_at,
                    updated_at=updated_at,
                )
            )

        return session_id


def _extract_tool_results(content: Any) -> list[dict[str, Any]]:
    if not isinstance(content, list):
        return []
    results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
    return results


def _parse_claude_permission(raw: Any) -> tuple[str | None, str | None]:
    if raw is None:
        return None, None
    if isinstance(raw, str):
        val = raw.strip().lower()
        if not val:
            return None, None
        if "deny" in val or "reject" in val:
            return "denied", None
        if "escalat" in val or "bypass" in val:
            return "escalated", None
        if "allow" in val or "approve" in val:
            return "allowed", None
        return val, None
    if isinstance(raw, dict):
        dec = raw.get("decision") or raw.get("behavior") or raw.get("type")
        reason = raw.get("reason") or raw.get("source")
        ignore_all("Claude permissionDecision details", raw)
        norm_dec, _ = _parse_claude_permission(str(dec) if dec else None)
        return norm_dec, str(reason) if isinstance(reason, str) and reason else None
    return None, None


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for b in content:
            if isinstance(b, str):
                parts.append(b)
            elif isinstance(b, dict) and b.get("type") == "text":
                txt = b.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
                ignore("Text block type field", b, "type")
            elif isinstance(b, dict):
                ignore_all("Non-text user content block", b)
        return "\n".join(parts)
    return ""
