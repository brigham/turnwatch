"""Gemini CLI session translator (`.jsonl` with `message_update` patching + legacy `.json`)."""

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


class GeminiTranslator:
    """Translator for Gemini CLI `~/.gemini/tmp/<project-hash>/chats/session-*.{jsonl,json}`."""

    name = "gemini"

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
            base = Path(env_map.get("GEMINI_CLI_HOME") or "~/.gemini").expanduser()
            tmp_dir = base / "tmp"
            search_paths = [tmp_dir] if tmp_dir.is_dir() else []

        for root in search_paths:
            if root.is_file() and root.suffix in (".jsonl", ".json"):
                self._add_candidate(root, candidates, seen)
                continue
            if not root.is_dir():
                continue
            for pat in ("session-*.jsonl", "session-*.json"):
                for p in root.rglob(pat):
                    self._add_candidate(p, candidates, seen)
            if custom_dirs:
                for pat in ("*.jsonl", "*.json"):
                    for p in root.rglob(pat):
                        self._add_candidate(p, candidates, seen)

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
        if existing_src is not None:
            if existing_src.mtime_ns == st.st_mtime_ns and existing_src.file_size == st.st_size:
                native_id = existing_src.native_id or candidate.native_id or Path(uri).stem
                return [f"{self.name}:{native_id}"]

        path = Path(uri)
        if path.suffix == ".json":
            return self._ingest_json_file(
                uri,
                st,
                source_id,
                store,
                tracker,
                include_outputs=include_outputs,
                include_thinking=include_thinking,
            )
        return self._ingest_jsonl_file(
            uri,
            st,
            source_id,
            store,
            tracker,
            include_outputs=include_outputs,
            include_thinking=include_thinking,
        )

    def _ingest_json_file(
        self,
        uri: str,
        st: os.stat_result,
        source_id: str,
        store: CanonicalStore,
        tracker: SchemaTracker | None,
        *,
        include_outputs: bool = False,
        include_thinking: bool = False,
    ) -> list[str]:
        raw = Path(uri).read_text(encoding="utf-8", errors="replace")
        try:
            doc = parse_json(raw, tracker)
        except json.JSONDecodeError:
            return []
        if not isinstance(doc, dict):
            return []

        native_sid = str(doc.get("sessionId") or Path(uri).stem)
        started_at = doc.get("startTime")
        updated_at = doc.get("lastUpdated")
        ignore("Gemini JSON root metadata", doc, "projectHash", "kind", "directories")
        messages = doc.get("messages")
        msg_list = messages if isinstance(messages, list) else []

        sid = self._persist_messages(
            uri=uri,
            st=st,
            source_id=source_id,
            cursor_type="mtime_hash",
            cursor_value=f"{st.st_mtime_ns}:{st.st_size}",
            native_sid=native_sid,
            started_at=started_at if isinstance(started_at, str) else None,
            updated_at=updated_at if isinstance(updated_at, str) else None,
            messages=msg_list,
            store=store,
            tracker=tracker,
            include_outputs=include_outputs,
            include_thinking=include_thinking,
        )
        if tracker is not None:
            tracker.collect(doc, "session_json")
        return [sid]

    def _ingest_jsonl_file(
        self,
        uri: str,
        st: os.stat_result,
        source_id: str,
        store: CanonicalStore,
        tracker: SchemaTracker | None,
        *,
        include_outputs: bool = False,
        include_thinking: bool = False,
    ) -> list[str]:
        # Reconstruct patched message stream (handling `message_update` and `$set` patches)
        raw_bytes = Path(uri).read_bytes()
        last_nl = raw_bytes.rfind(b"\n")
        if last_nl == -1:
            return []
        complete_bytes = raw_bytes[: last_nl + 1]

        native_sid = Path(uri).stem
        started_at: str | None = None
        updated_at: str | None = None
        messages_by_id: dict[str, dict[str, Any]] = {}
        message_order: list[str] = []
        header_recs: list[dict[str, Any]] = []
        anon_idx = 0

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
            if rec_type is None:
                # Session header or `$set` metadata patch
                if rec.get("sessionId"):
                    native_sid = str(rec.get("sessionId"))
                if isinstance(rec.get("startTime"), str):
                    started_at = rec.get("startTime")
                if isinstance(rec.get("lastUpdated"), str):
                    updated_at = rec.get("lastUpdated")
                patch_set = rec.get("$set")
                if isinstance(patch_set, dict):
                    if isinstance(patch_set.get("lastUpdated"), str):
                        updated_at = patch_set.get("lastUpdated")
                    set_msgs = patch_set.get("messages")
                    if isinstance(set_msgs, list):
                        messages_by_id.clear()
                        message_order.clear()
                        for sm in set_msgs:
                            if not isinstance(sm, dict):
                                continue
                            mid = str(sm.get("id") or f"anon-{anon_idx}")
                            anon_idx += 1
                            if mid not in messages_by_id:
                                message_order.append(mid)
                            messages_by_id[mid] = sm
                    ignore("Gemini $set session metadata patch keys", patch_set, "summary")
                ignore("Gemini session header metadata", rec, "projectHash", "kind")
                if tracker is not None:
                    header_recs.append(rec)
                continue

            if rec_type == "message_update":
                target_id = rec.get("id")
                if isinstance(target_id, str) and target_id in messages_by_id:
                    target = messages_by_id[target_id]
                    # Patch earlier message in place (preserving TrackedDict awareness)
                    for k in ("content", "toolCalls", "model", "timestamp"):
                        if k in rec:
                            target[k] = rec.get(k)
                ignore(
                    "Gemini message_update envelope fields",
                    rec,
                    "thoughts",
                    "tokens",
                    "content",
                    "toolCalls",
                    "model",
                    "timestamp",
                )
                if tracker is not None:
                    tracker.collect(rec, "message_update")
                continue

            msg_id = str(rec.get("id") or f"anon-{anon_idx}")
            anon_idx += 1
            if msg_id not in messages_by_id:
                message_order.append(msg_id)
            messages_by_id[msg_id] = rec

        ordered_msgs = [messages_by_id[mid] for mid in message_order]
        sid = self._persist_messages(
            uri=uri,
            st=st,
            source_id=source_id,
            cursor_type="byte_offset",
            cursor_value=str(len(complete_bytes)),
            native_sid=native_sid,
            started_at=started_at,
            updated_at=updated_at,
            messages=ordered_msgs,
            store=store,
            tracker=tracker,
            include_outputs=include_outputs,
            include_thinking=include_thinking,
        )
        if tracker is not None:
            for hrec in header_recs:
                tracker.collect(hrec, "header")
        return [sid]

    def _persist_messages(
        self,
        *,
        uri: str,
        st: os.stat_result,
        source_id: str,
        cursor_type: str,
        cursor_value: str,
        native_sid: str,
        started_at: str | None,
        updated_at: str | None,
        messages: list[dict[str, Any]],
        store: CanonicalStore,
        tracker: SchemaTracker | None,
        include_outputs: bool = False,
        include_thinking: bool = False,
    ) -> str:
        session_id = f"{self.name}:{native_sid}"
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        session_model: str | None = None
        turn_index = 0
        tool_seq = 0
        msg_seq = 0
        current_turn_id: str | None = None

        with store.transaction():
            store.upsert_source(
                SourceRecord(
                    id=source_id,
                    harness=self.name,
                    uri=uri,
                    native_id=native_sid,
                    cursor_type=cursor_type,  # type: ignore[arg-type]
                    cursor_value=cursor_value,
                    file_size=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                    last_ingested_at=now_iso,
                )
            )
            store.upsert_session(
                SessionRecord(
                    id=session_id,
                    harness=self.name,
                    native_id=native_sid,
                    source_id=source_id,
                    root_session_id=session_id,
                    cwd=None,
                    model=session_model,
                    started_at=started_at,
                    updated_at=updated_at,
                )
            )

            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                mtype = str(msg.get("type") or "")
                ts = msg.get("timestamp")
                if isinstance(ts, str) and ts:
                    if started_at is None:
                        started_at = ts
                    updated_at = ts

                if mtype == "user":
                    msg_id = msg.get("id")
                    prompt_text = _extract_gemini_text(msg.get("content"))
                    if prompt_text.strip():
                        turn_index += 1
                        current_turn_id = f"{session_id}:turn:{turn_index}"
                        store.upsert_turn(
                            TurnRecord(
                                id=current_turn_id,
                                session_id=session_id,
                                turn_index=turn_index,
                                native_id=str(msg_id) if msg_id else None,
                                prompt_text=prompt_text,
                                started_at=ts if isinstance(ts, str) else None,
                                ended_at=ts if isinstance(ts, str) else None,
                            )
                        )

                elif mtype == "gemini":
                    model = msg.get("model")
                    if isinstance(model, str) and model:
                        session_model = model
                    resp_text = _extract_gemini_text(msg.get("content"))
                    msg_native_id = msg.get("id")
                    tokens = msg.get("tokens")
                    raw_thoughts = msg.get("thoughts") if include_thinking else None
                    ignore(
                        "Gemini assistant thinking text",
                        msg,
                        "thoughts",
                    )

                    if include_thinking and raw_thoughts is not None:
                        th_txt = cap_output(_extract_gemini_thoughts(raw_thoughts), max_chars=32_768)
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
                                    native_id=str(msg_native_id) if msg_native_id else None,
                                    text=th_txt.strip(),
                                    created_at=ts if isinstance(ts, str) else None,
                                )
                            )

                    if isinstance(tokens, dict):
                        usage_key = str(msg_native_id) if msg_native_id else f"m-{msg_seq}"
                        store.upsert_usage_event(
                            UsageEventRecord(
                                id=f"{session_id}:usage:{usage_key}",
                                session_id=session_id,
                                turn_id=current_turn_id,
                                input_tokens=int(tokens.get("input") or 0),
                                output_tokens=int(tokens.get("output") or 0),
                                cache_read_tokens=int(tokens.get("cached") or 0),
                                reasoning_tokens=int(tokens.get("thoughts") or 0),
                            )
                        )
                        ignore("Gemini tokens auxiliary/derived counts", tokens, "tool", "total")

                    if resp_text.strip():
                        msg_seq += 1
                        store.upsert_assistant_message(
                            AssistantMessageRecord(
                                id=f"{session_id}:msg:{msg_seq}",
                                session_id=session_id,
                                turn_id=current_turn_id,
                                seq=msg_seq,
                                after_tool_seq=tool_seq,
                                native_id=str(msg_native_id) if msg_native_id else None,
                                text=resp_text.strip(),
                                created_at=ts if isinstance(ts, str) else None,
                            )
                        )

                    tool_calls = msg.get("toolCalls")
                    if isinstance(tool_calls, list):
                        for tc in tool_calls:
                            if not isinstance(tc, dict):
                                continue
                            t_name = str(tc.get("name") or "")
                            tc_id = tc.get("id")
                            raw_args = tc.get("args")
                            args_dict = dict(raw_args) if isinstance(raw_args, dict) else {}
                            ignore_all("Tool args preserved losslessly in args_json", raw_args)
                            raw_tc_status = str(tc.get("status") or "").lower()
                            tc_status = _map_gemini_status(raw_tc_status)
                            perm_dec = "denied" if raw_tc_status in ("cancelled", "canceled") else None
                            perm_reason = "cancelled" if perm_dec else None
                            tc_ts = tc.get("timestamp") or ts
                            out_text = (
                                cap_output(tc.get("resultDisplay") or tc.get("result"))
                                if include_outputs
                                else None
                            )
                            ignore(
                                "Gemini toolCall UI display & raw result fields",
                                tc,
                                "description",
                                "displayName",
                                "renderOutputAsMarkdown",
                                "result",
                                "resultDisplay",
                            )

                            tool_seq += 1
                            native_call_id = str(tc_id) if tc_id else str(tool_seq)
                            call_id = f"{session_id}:call:{native_call_id}"
                            category, is_known = categorize_tool(t_name)
                            if tracker is not None and not is_known:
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
                                    status=tc_status,
                                    output_text=out_text,
                                    permission_decision=perm_dec,
                                    permission_reason=perm_reason,
                                    started_at=tc_ts if isinstance(tc_ts, str) else None,
                                    ended_at=tc_ts if isinstance(tc_ts, str) else None,
                                )
                            )
                            files, nets = extract_facts(
                                tool_call_id=call_id,
                                session_id=session_id,
                                turn_id=current_turn_id,
                                tool_name=t_name,
                                category=category,
                                args=args_dict,
                                cwd=None,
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

                elif mtype in ("info", "error", "warning"):
                    ignore_all("Gemini CLI informational status record", msg)
                else:
                    if tracker is not None and mtype:
                        tracker.record_unknown("record_type", mtype)
                    ignore_all("Unknown Gemini record type already reported", msg)

                if tracker is not None:
                    tracker.collect(msg, mtype or "unknown")

            store.upsert_session(
                SessionRecord(
                    id=session_id,
                    harness=self.name,
                    native_id=native_sid,
                    source_id=source_id,
                    root_session_id=session_id,
                    cwd=None,
                    model=session_model,
                    started_at=started_at,
                    updated_at=updated_at,
                )
            )

        return session_id


def _extract_gemini_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
                    ignore("Gemini text content part type", item, "type")
                else:
                    ignore_all("Non-text Gemini content part", item)
        return "\n".join(parts)
    return ""


def _extract_gemini_thoughts(thoughts: Any) -> str:
    if isinstance(thoughts, str):
        return thoughts
    if isinstance(thoughts, list):
        parts: list[str] = []
        for item in thoughts:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                subj = item.get("subject")
                desc = item.get("description") or item.get("text")
                ignore_all("Gemini thought object fields", item)
                if subj and desc:
                    parts.append(f"{subj}: {desc}")
                elif desc:
                    parts.append(str(desc))
        return "\n".join(parts)
    return ""


def _map_gemini_status(raw: Any) -> ToolStatus:
    s = str(raw or "").lower()
    if s in ("success", "ok", "completed"):
        return "ok"
    if s in ("error", "failed", "cancelled", "canceled"):
        return "error"
    if s in ("pending", "executing", "running", "validating"):
        return "pending"
    return "unknown"
