"""Antigravity CLI transcript JSONL translator."""

from __future__ import annotations

from collections import deque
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


class AntigravityTranslator:
    """Translator for Antigravity CLI `~/.gemini/antigravity-cli/brain/<uuid>/.system_generated/logs/transcript_full.jsonl`."""

    name = "antigravity"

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
            base = Path(
                env_map.get("ANTIGRAVITY_CLI_HOME") or "~/.gemini/antigravity-cli"
            ).expanduser()
            brain_dir = base / "brain"
            search_paths = [brain_dir] if brain_dir.is_dir() else []

        for root in search_paths:
            if root.is_file() and root.suffix == ".jsonl":
                self._add_candidate(root, candidates, seen)
                continue
            if not root.is_dir():
                continue

            # Standard brain/<uuid>/.system_generated/logs/ layout (prefer transcript_full.jsonl)
            try:
                children = list(root.iterdir())
            except OSError:
                children = []
            for child in children:
                if not child.is_dir():
                    continue
                logs_dir = child / ".system_generated" / "logs"
                if not logs_dir.is_dir():
                    continue
                full_log = logs_dir / "transcript_full.jsonl"
                compact_log = logs_dir / "transcript.jsonl"
                chosen = full_log if full_log.is_file() else (compact_log if compact_log.is_file() else None)
                if chosen is not None:
                    self._add_candidate(chosen, candidates, seen, native_id=child.name)

            # Direct logs dir or custom dir containing transcript*.jsonl
            if custom_dirs:
                full_log = root / "transcript_full.jsonl"
                compact_log = root / "transcript.jsonl"
                if full_log.is_file():
                    self._add_candidate(full_log, candidates, seen)
                elif compact_log.is_file():
                    self._add_candidate(compact_log, candidates, seen)
                else:
                    for p in root.rglob("transcript_full.jsonl"):
                        self._add_candidate(p, candidates, seen)

        candidates.sort(key=lambda c: c.mtime_ns, reverse=True)
        return candidates

    def _add_candidate(
        self,
        path: Path,
        out: list[SourceCandidate],
        seen: set[str],
        *,
        native_id: str | None = None,
    ) -> None:
        try:
            real = os.path.realpath(path)
            st = os.stat(real)
        except OSError:
            return
        if real in seen:
            return
        seen.add(real)

        if native_id is None:
            # Infer <uuid> from .../<uuid>/.system_generated/logs/transcript_full.jsonl
            parts = Path(real).parts
            if len(parts) >= 4 and parts[-3] == ".system_generated" and parts[-2] == "logs":
                native_id = parts[-4]
            else:
                native_id = path.stem

        out.append(
            SourceCandidate(
                harness=self.name,
                uri=real,
                native_id=native_id,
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
                native_id = existing_src.native_id or candidate.native_id or Path(uri).stem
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

        native_session_id = candidate.native_id or Path(uri).stem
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
        session_model: str | None = existing_session.model if existing_session else None
        session_title: str | None = existing_session.title if existing_session else None
        started_at: str | None = existing_session.started_at if existing_session else None
        updated_at: str | None = existing_session.updated_at if existing_session else None

        # FIFO queue of pending tool call native_ids awaiting positional tool-result records
        pending_calls: deque[str] = deque()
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
                    root_session_id=session_id,
                    cwd=None,  # Antigravity does not record cwd in transcripts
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

                rec_type = str(rec.get("type") or "")
                ts = rec.get("created_at")
                if isinstance(ts, str) and ts:
                    if started_at is None:
                        started_at = ts
                    updated_at = ts

                step_index = rec.get("step_index")
                rec_status = rec.get("status")
                ignore("Antigravity envelope metadata", rec, "source", "truncated_fields")

                if rec_type == "USER_INPUT":
                    raw_prompt = _extract_text(rec.get("content"))
                    prompt_text, turn_meta = _split_user_input(raw_prompt)
                    if prompt_text.strip():
                        if session_title is None:
                            session_title = _make_title(prompt_text)
                        turn_index += 1
                        current_turn_id = f"{session_id}:turn:{turn_index}"
                        pending_calls.clear()
                        store.upsert_turn(
                            TurnRecord(
                                id=current_turn_id,
                                session_id=session_id,
                                turn_index=turn_index,
                                native_id=str(step_index) if step_index is not None else None,
                                prompt_text=prompt_text,
                                metadata_json=(
                                    json.dumps(turn_meta, ensure_ascii=False, sort_keys=True)
                                    if turn_meta
                                    else None
                                ),
                                started_at=ts if isinstance(ts, str) else None,
                                ended_at=ts if isinstance(ts, str) else None,
                            )
                        )

                elif rec_type == "PLANNER_RESPONSE":
                    model = rec.get("model")
                    if isinstance(model, str) and model:
                        session_model = model
                    resp_text = _extract_text(rec.get("content"))
                    raw_thinking = rec.get("thinking") if include_thinking else None
                    in_toks = rec.get("input_tokens")
                    out_toks = rec.get("output_tokens")
                    cache_toks = rec.get("cache_read_tokens")
                    ignore(
                        "Antigravity planner thinking text",
                        rec,
                        "thinking",
                    )

                    if include_thinking and isinstance(raw_thinking, str) and raw_thinking.strip():
                        th_txt = cap_output(raw_thinking, max_chars=32_768)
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
                                    native_id=str(step_index) if step_index is not None else None,
                                    text=th_txt.strip(),
                                    created_at=ts if isinstance(ts, str) else None,
                                )
                            )

                    if any(isinstance(v, (int, float)) and v for v in (in_toks, out_toks, cache_toks)):
                        step_key = str(step_index) if step_index is not None else f"m-{msg_seq}"
                        store.upsert_usage_event(
                            UsageEventRecord(
                                id=f"{session_id}:usage:{step_key}",
                                session_id=session_id,
                                turn_id=current_turn_id,
                                input_tokens=int(in_toks or 0),
                                output_tokens=int(out_toks or 0),
                                cache_read_tokens=int(cache_toks or 0),
                            )
                        )

                    if resp_text.strip():
                        msg_seq += 1
                        store.upsert_assistant_message(
                            AssistantMessageRecord(
                                id=f"{session_id}:msg:{msg_seq}",
                                session_id=session_id,
                                turn_id=current_turn_id,
                                seq=msg_seq,
                                after_tool_seq=tool_seq,
                                native_id=str(step_index) if step_index is not None else None,
                                text=resp_text.strip(),
                                created_at=ts if isinstance(ts, str) else None,
                            )
                        )

                    tool_calls = rec.get("tool_calls")
                    if isinstance(tool_calls, list):
                        for tc in tool_calls:
                            if not isinstance(tc, dict):
                                continue
                            t_name = str(tc.get("name") or "")
                            raw_args = tc.get("args")
                            args_dict = dict(raw_args) if isinstance(raw_args, dict) else {}
                            ignore_all("Tool args preserved losslessly in args_json", raw_args)

                            tool_seq += 1
                            native_call_id = f"step-{step_index}-call-{tool_seq}"
                            call_id = f"{session_id}:call:{native_call_id}"
                            category, is_known = categorize_tool(t_name)
                            if tracker is not None and not is_known:
                                tracker.record_unknown("tool_name", t_name)

                            sandboxed: bool | None = None
                            perm_decision: str | None = None
                            if category == "shell":
                                bypass = args_dict.get("BypassSandbox")
                                if bypass is True:
                                    sandboxed = False
                                    perm_decision = "escalated"
                                else:
                                    sandboxed = True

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
                                    sandboxed=sandboxed,
                                    permission_decision=perm_decision,
                                    started_at=ts if isinstance(ts, str) else None,
                                )
                            )
                            pending_calls.append(native_call_id)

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

                else:
                    # Positional tool-result record (RUN_COMMAND, VIEW_FILE, CODE_ACTION, GENERIC, etc.)
                    result_content = rec.get("content")
                    ignore_all("Antigravity structured tool-result content if non-string", result_content)
                    if pending_calls:
                        matched_native_id = pending_calls.popleft()
                        status, err_text, perm_dec, perm_reason = _map_result_status(
                            rec_status, result_content
                        )
                        out_text = cap_output(result_content) if include_outputs else None
                        store.update_tool_call_result(
                            session_id,
                            matched_native_id,
                            status=status,
                            error_text=err_text,
                            output_text=out_text,
                            permission_decision=perm_dec,
                            permission_reason=perm_reason,
                            ended_at=ts if isinstance(ts, str) else None,
                        )
                    if current_turn_id and isinstance(ts, str):
                        store.upsert_turn(
                            TurnRecord(
                                id=current_turn_id,
                                session_id=session_id,
                                turn_index=turn_index,
                                ended_at=ts,
                            )
                        )

                if tracker is not None:
                    tracker.collect(rec, rec_type or "unknown")

            store.upsert_session(
                SessionRecord(
                    id=session_id,
                    harness=self.name,
                    native_id=native_session_id,
                    source_id=source_id,
                    root_session_id=session_id,
                    title=session_title,
                    cwd=None,
                    model=session_model,
                    started_at=started_at,
                    updated_at=updated_at,
                )
            )

        return [session_id]


def _extract_text(content: Any) -> str:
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
                ignore_all("Antigravity structured content block", item)
        return "\n".join(parts)
    if isinstance(content, dict):
        ignore_all("Antigravity dict content", content)
        txt = content.get("text")
        return txt if isinstance(txt, str) else ""
    return ""


_XML_BLOCK_RE = re.compile(r"<([A-Z][A-Z0-9_]*)>\s*(.*?)\s*</\1>", re.DOTALL)
_EXIT_CODE_RE = re.compile(r"^Command exited with code (\d+)\.", re.MULTILINE)


def _make_title(prompt: str, max_len: int = 64) -> str:
    one_line = " ".join(prompt.split())
    if len(one_line) <= max_len:
        return one_line
    return one_line[: max_len - 1] + "…"


def peek_session_title(uri: str, *, max_bytes: int = 16_384) -> str | None:
    """Fast, read-only peek at the first USER_INPUT line to label an uningested session."""
    try:
        with open(uri, "rb") as fh:
            chunk = fh.read(max_bytes)
    except OSError:
        return None
    for raw_line in chunk.splitlines():
        if not raw_line.strip():
            continue
        try:
            rec = json.loads(raw_line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and rec.get("type") == "USER_INPUT":
            raw_prompt = _extract_text(rec.get("content"))
            prompt_text, _ = _split_user_input(raw_prompt)
            if prompt_text.strip():
                return _make_title(prompt_text)
    return None


def _split_user_input(raw: str) -> tuple[str, dict[str, str]]:
    """Extract `<USER_REQUEST>` body and preserve sibling XML blocks as turn metadata."""
    matches = list(_XML_BLOCK_RE.finditer(raw))
    if not matches:
        return raw, {}

    prompt: str | None = None
    metadata: dict[str, str] = {}
    for m in matches:
        tag = m.group(1)
        body = m.group(2).strip()
        if tag == "USER_REQUEST":
            prompt = body
        elif body:
            metadata[tag.lower()] = body

    if prompt is None:
        return raw, {}
    return prompt, metadata


def _map_result_status(
    raw_status: Any, content: Any
) -> tuple[ToolStatus, str | None, str | None, str | None]:
    s = str(raw_status or "").upper()
    if isinstance(content, str):
        lower = content[:400].lower()
        if "user denied permission" in lower or "permission check failed" in lower:
            return "error", "permission denied", "denied", "user denied permission"

    if "ERROR" in s or "FAIL" in s or "CANCEL" in s:
        return "error", None, None, None

    # Antigravity run_command wraps stdout/stderr after "\n\nCommand output:" with a header
    # like "Command exited with code 128." even when the step status is "DONE".
    if isinstance(content, str):
        header = content.split("\n\nCommand output:", 1)[0]
        m = _EXIT_CODE_RE.search(header)
        if m:
            code = int(m.group(1))
            if code != 0:
                return "error", f"exit code {code}", None, None

    return "ok", None, None, None
