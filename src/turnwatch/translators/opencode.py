"""OpenCode SQLite (`opencode.db`) read-only session translator."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import time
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

# Documented ignored SQLite tables in opencode.db (for --warn-unhandled)
_IGNORED_TABLES: dict[str, str] = {
    "account": "User account credentials/profile",
    "account_state": "Account sync state",
    "control_account": "Control-plane account metadata",
    "credential": "Auth credentials",
    "data_migration": "Internal DB migration log",
    "event": "Internal event bus log",
    "event_sequence": "Internal event sequence counter",
    "migration": "Internal schema migration table",
    "permission": "Tool permission grants",
    "project": "Project registry metadata",
    "project_directory": "Project directory mapping",
    "session_context_epoch": "Context compaction epoch markers",
    "session_input": "Draft input buffer",
    "session_share": "Shared session URLs",
    "todo": "UI todo list items",
    "workspace": "Workspace metadata",
}

_V1_READ_COLUMNS: dict[str, tuple[str, ...]] = {
    "session": ("id", "parent_id", "directory", "title", "agent", "model", "permission", "time_created", "time_updated"),
    "message": ("id", "session_id", "time_created", "time_updated", "data"),
    "part": ("id", "message_id", "session_id", "time_created", "time_updated", "data"),
}

_V1_IGNORED_COLUMNS: dict[str, dict[str, str]] = {
    "session": {
        "project_id": "Internal project FK",
        "workspace_id": "Internal workspace FK",
        "slug": "Human-readable URL slug",
        "path": "Duplicate of directory",
        "version": "OpenCode app version",
        "share_url": "External share URL",
        "summary_additions": "Aggregate diff stat",
        "summary_deletions": "Aggregate diff stat",
        "summary_files": "Aggregate diff stat",
        "summary_diffs": "Aggregate diff payload",
        "metadata": "Auxiliary session metadata",
        "cost": "Billing cost aggregate",
        "tokens_input": "Token usage aggregate",
        "tokens_output": "Token usage aggregate",
        "tokens_reasoning": "Token usage aggregate",
        "tokens_cache_read": "Token usage aggregate",
        "tokens_cache_write": "Token usage aggregate",
        "revert": "UI revert checkpoint",
        "time_compacting": "Compaction timestamp",
        "time_archived": "Archive timestamp",
    },
    "message": {},
    "part": {},
}

_IGNORED_PART_TYPES: dict[str, str] = {
    "reasoning": "Model chain-of-thought reasoning block",
    "step-start": "Step lifecycle boundary marker",
    "step-finish": "Step cost/token summary marker",
    "snapshot": "Git/file snapshot marker",
    "patch": "Internal step patch summary",
    "file": "Attached file metadata",
    "subtask": "Subtask marker",
    "agent": "Agent handoff marker",
    "retry": "Retry telemetry marker",
}


class OpenCodeTranslator:
    """Read-only translator for OpenCode's WAL-mode SQLite database."""

    name = "opencode"

    def discover(
        self,
        custom_dirs: Sequence[Path] = (),
        env: Mapping[str, str] | None = None,
    ) -> list[SourceCandidate]:
        env_map = env if env is not None else os.environ
        db_paths = self._find_db_paths(custom_dirs, env_map)
        candidates: list[SourceCandidate] = []

        for db_path in db_paths:
            try:
                real_db = os.path.realpath(db_path)
                st = os.stat(real_db)
            except OSError:
                continue

            try:
                conn = _open_readonly_sqlite(real_db)
            except sqlite3.Error:
                continue

            try:
                tables = _existing_tables(conn)
                if "session" in tables:
                    rows = conn.execute(
                        """
                        SELECT id, time_updated, time_created
                        FROM session
                        WHERE parent_id IS NULL
                        ORDER BY COALESCE(time_updated, time_created, 0) DESC
                        """
                    ).fetchall()
                    for sid, t_upd, t_cre in rows:
                        ts_ms = int(t_upd or t_cre or 0)
                        mtime_ns = ts_ms * 1_000_000 if ts_ms > 0 else st.st_mtime_ns
                        candidates.append(
                            SourceCandidate(
                                harness=self.name,
                                uri=f"{real_db}#v1:{sid}",
                                native_id=str(sid),
                                mtime_ns=mtime_ns,
                                file_size=st.st_size,
                            )
                        )
                if "session_v2" in tables:
                    rows = conn.execute(
                        """
                        SELECT id, time_updated, time_created
                        FROM session_v2
                        ORDER BY COALESCE(time_updated, time_created, 0) DESC
                        """
                    ).fetchall()
                    for sid, t_upd, t_cre in rows:
                        ts_ms = int(t_upd or t_cre or 0)
                        mtime_ns = ts_ms * 1_000_000 if ts_ms > 0 else st.st_mtime_ns
                        candidates.append(
                            SourceCandidate(
                                harness=self.name,
                                uri=f"{real_db}#v2:{sid}",
                                native_id=str(sid),
                                mtime_ns=mtime_ns,
                                file_size=st.st_size,
                            )
                        )
            except sqlite3.Error:
                continue
            finally:
                conn.close()

        candidates.sort(key=lambda c: c.mtime_ns, reverse=True)
        return candidates

    def _find_db_paths(
        self,
        custom_dirs: Sequence[Path],
        env_map: Mapping[str, str],
    ) -> list[Path]:
        found: list[Path] = []
        seen: set[str] = set()

        if custom_dirs:
            for raw in custom_dirs:
                p = Path(raw).expanduser()
                if p.is_file() and p.suffix == ".db":
                    real = os.path.realpath(p)
                    if real not in seen:
                        seen.add(real)
                        found.append(Path(real))
                elif p.is_dir():
                    for db in p.rglob("*.db"):
                        real = os.path.realpath(db)
                        if real not in seen:
                            seen.add(real)
                            found.append(Path(real))
        else:
            xdg = env_map.get("XDG_DATA_HOME")
            base = Path(xdg).expanduser() if xdg else Path("~/.local/share").expanduser()
            default_db = base / "opencode" / "opencode.db"
            if default_db.is_file():
                found.append(default_db)

        return found

    def ingest(
        self,
        candidate: SourceCandidate,
        store: CanonicalStore,
        tracker: SchemaTracker | None = None,
        *,
        include_outputs: bool = False,
        include_thinking: bool = False,
    ) -> list[str]:
        db_path, schema_ver, target_sid = _parse_uri(candidate.uri, candidate.native_id)
        if not db_path or not target_sid:
            return []

        try:
            st = os.stat(db_path)
        except OSError:
            return []

        conn = _open_readonly_sqlite(db_path)
        try:
            tables = _existing_tables(conn)
            if tracker is not None:
                read_tables = [t for t in ("session", "message", "part") if t in tables]
                ignored_tables = dict(_IGNORED_TABLES)
                for v2_t in ("session_v2", "session_message", "session_part"):
                    if v2_t in tables:
                        ignored_tables[v2_t] = "OpenCode V2 table (checked when ingesting V2 sessions)"
                tracker.check_sqlite_schema(
                    conn,
                    read_tables=read_tables,
                    ignored_tables=ignored_tables,
                    read_columns=_V1_READ_COLUMNS,
                    ignored_columns=_V1_IGNORED_COLUMNS,
                )

            if schema_ver == "v2" and "session_v2" in tables:
                return self._ingest_v2(conn, db_path, st, target_sid, store, tracker)
            return self._ingest_v1(
                conn,
                db_path,
                st,
                target_sid,
                store,
                tracker,
                include_outputs=include_outputs,
                include_thinking=include_thinking,
            )
        finally:
            conn.close()

    def _ingest_v1(
        self,
        conn: sqlite3.Connection,
        db_path: str,
        st: os.stat_result,
        root_native_id: str,
        store: CanonicalStore,
        tracker: SchemaTracker | None,
        *,
        include_outputs: bool = False,
        include_thinking: bool = False,
    ) -> list[str]:
        session_cols = {
            r[1] for r in conn.execute("PRAGMA table_info(session)").fetchall()
        }
        perm_expr = "permission" if "permission" in session_cols else "NULL AS permission"
        perm_expr_s = "s.permission" if "permission" in session_cols else "NULL AS permission"
        # Gather root session + any descendant subagent sessions via parent_id
        session_rows = conn.execute(
            f"""
            WITH RECURSIVE tree AS (
                SELECT id, parent_id, directory, title, agent, model, {perm_expr}, time_created, time_updated
                FROM session WHERE id = ?
                UNION ALL
                SELECT s.id, s.parent_id, s.directory, s.title, s.agent, s.model, {perm_expr_s}, s.time_created, s.time_updated
                FROM session s
                JOIN tree t ON s.parent_id = t.id
            )
            SELECT id, parent_id, directory, title, agent, model, permission, time_created, time_updated
            FROM tree
            ORDER BY COALESCE(time_created, 0) ASC
            """,
            (root_native_id,),
        ).fetchall()

        if not session_rows:
            return []

        affected: list[str] = []
        root_canonical_id = f"{self.name}:{root_native_id}"
        # Track child session_id -> (parent_turn_id, parent_tool_call_id) from parent `task` calls
        subagent_links: dict[str, tuple[str | None, str | None]] = {}
        # Fallback: parent session_id -> list[(turn_id, started_ms)]
        parent_turn_times: dict[str, list[tuple[str, int]]] = {}
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        with store.transaction():
            for row in session_rows:
                native_sid = str(row["id"])
                parent_native = str(row["parent_id"]) if row["parent_id"] else None
                session_id = f"{self.name}:{native_sid}"
                parent_session_id = f"{self.name}:{parent_native}" if parent_native else None
                uri = f"{db_path}#v1:{native_sid}"
                source_id = f"{self.name}:{uri}"

                existing_src = store.get_source(self.name, uri)
                last_updated_ms = int(row["time_updated"] or row["time_created"] or 0)
                if existing_src is not None and existing_src.cursor_value == str(last_updated_ms):
                    affected.append(session_id)
                    continue

                # Resolve parent turn linkage for subagents
                p_turn_id, p_call_id = subagent_links.get(native_sid, (None, None))
                if p_turn_id is None and parent_session_id and parent_session_id in parent_turn_times:
                    created_ms = int(row["time_created"] or 0)
                    p_turn_id = _match_turn_by_time(parent_turn_times[parent_session_id], created_ms)

                store.upsert_source(
                    SourceRecord(
                        id=source_id,
                        harness=self.name,
                        uri=uri,
                        native_id=native_sid,
                        cursor_type="rowid",
                        cursor_value=str(last_updated_ms),
                        file_size=st.st_size,
                        mtime_ns=st.st_mtime_ns,
                        last_ingested_at=now_iso,
                    )
                )

                session_cwd = str(row["directory"]) if row["directory"] else None
                session_model = str(row["model"]) if row["model"] else None
                session_perm = str(row["permission"]) if row["permission"] else None
                agent_role = (
                    str(row["agent"])
                    if row["agent"]
                    else ("subagent" if parent_session_id else "main")
                )
                store.upsert_session(
                    SessionRecord(
                        id=session_id,
                        harness=self.name,
                        native_id=native_sid,
                        source_id=source_id,
                        root_session_id=root_canonical_id,
                        parent_session_id=parent_session_id,
                        parent_turn_id=p_turn_id,
                        parent_tool_call_id=p_call_id,
                        agent_role=agent_role,
                        title=str(row["title"]) if row["title"] else None,
                        cwd=session_cwd,
                        model=session_model,
                        permission_mode=session_perm,
                        started_at=_ms_to_iso(row["time_created"]),
                        updated_at=_ms_to_iso(row["time_updated"]),
                    )
                )

                # Load messages and parts for this session
                msg_rows = conn.execute(
                    """
                    SELECT id, time_created, time_updated, data
                    FROM message
                    WHERE session_id = ?
                    ORDER BY COALESCE(time_created, 0) ASC, id ASC
                    """,
                    (native_sid,),
                ).fetchall()

                part_rows = conn.execute(
                    """
                    SELECT id, message_id, time_created, time_updated, data
                    FROM part
                    WHERE session_id = ?
                    ORDER BY COALESCE(time_created, 0) ASC, id ASC
                    """,
                    (native_sid,),
                ).fetchall()

                parts_by_msg: dict[str, list[sqlite3.Row]] = {}
                for pr in part_rows:
                    parts_by_msg.setdefault(str(pr["message_id"]), []).append(pr)

                turn_index = 0
                tool_seq = 0
                msg_seq = 0
                current_turn_id: str | None = None
                turn_times: list[tuple[str, int]] = []

                for mr in msg_rows:
                    msg_id = str(mr["id"])
                    try:
                        mdata = parse_json(str(mr["data"]), tracker)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(mdata, dict):
                        continue

                    role = mdata.get("role")
                    model_id = mdata.get("modelID")
                    if isinstance(model_id, str) and model_id:
                        session_model = model_id

                    # Filter out synthetic compaction user messages
                    is_compaction = bool(mdata.get("summary") is True or mdata.get("compaction"))
                    msg_cost = mdata.get("cost")
                    msg_tokens = mdata.get("tokens")
                    ignore(
                        "OpenCode message metadata not needed in canonical store",
                        mdata,
                        "agent",
                        "finish",
                        "mode",
                        "model",
                        "parentID",
                        "path",
                        "providerID",
                        "summary",
                        "time",
                        "error",
                        "system",
                    )

                    if role == "assistant" and isinstance(msg_tokens, dict):
                        cache = msg_tokens.get("cache")
                        c_read = int(cache.get("read") or 0) if isinstance(cache, dict) else 0
                        c_write = int(cache.get("write") or 0) if isinstance(cache, dict) else 0
                        store.upsert_usage_event(
                            UsageEventRecord(
                                id=f"{session_id}:usage:{msg_id}",
                                session_id=session_id,
                                turn_id=current_turn_id,
                                input_tokens=int(msg_tokens.get("input") or 0),
                                output_tokens=int(msg_tokens.get("output") or 0),
                                cache_read_tokens=c_read,
                                cache_write_tokens=c_write,
                                reasoning_tokens=int(msg_tokens.get("reasoning") or 0),
                                cost_usd=float(msg_cost) if isinstance(msg_cost, (int, float)) else None,
                            )
                        )
                        ignore("OpenCode tokens total derived sum", msg_tokens, "total")
                    elif msg_tokens is not None:
                        ignore_all("Non-assistant message tokens", msg_tokens)

                    msg_parts = parts_by_msg.get(msg_id, [])
                    parsed_parts: list[tuple[sqlite3.Row, dict[str, Any]]] = []
                    for pr in msg_parts:
                        try:
                            pdata = parse_json(str(pr["data"]), tracker)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(pdata, dict):
                            parsed_parts.append((pr, pdata))
                            if pdata.get("type") == "compaction":
                                is_compaction = True

                    if role == "user":
                        if is_compaction:
                            for _, pdata in parsed_parts:
                                ignore_all("Compaction message part", pdata)
                        else:
                            text_chunks: list[str] = []
                            for _, pdata in parsed_parts:
                                ptype = pdata.get("type")
                                if ptype == "text":
                                    if not pdata.get("synthetic"):
                                        txt = pdata.get("text")
                                        if isinstance(txt, str) and txt.strip():
                                            text_chunks.append(txt)
                                    ignore("OpenCode text part metadata", pdata, "time", "synthetic", "ignored", "metadata")
                                else:
                                    ignore_all("Non-text user message part", pdata)

                            prompt_text = "\n".join(text_chunks).strip()
                            if prompt_text:
                                turn_index += 1
                                current_turn_id = f"{session_id}:turn:{turn_index}"
                                t_ms = int(mr["time_created"] or 0)
                                turn_times.append((current_turn_id, t_ms))
                                store.upsert_turn(
                                    TurnRecord(
                                        id=current_turn_id,
                                        session_id=session_id,
                                        turn_index=turn_index,
                                        native_id=msg_id,
                                        prompt_text=prompt_text,
                                        started_at=_ms_to_iso(mr["time_created"]),
                                        ended_at=_ms_to_iso(mr["time_updated"]),
                                    )
                                )

                    elif role == "assistant":
                        for pr, pdata in parsed_parts:
                            ptype = pdata.get("type")
                            if ptype == "tool":
                                t_name = str(pdata.get("tool") or pdata.get("name") or "")
                                call_native = str(pdata.get("callID") or pr["id"])
                                state = pdata.get("state")
                                ignore("OpenCode tool part envelope", pdata, "metadata")

                                args_dict: dict[str, Any] = {}
                                status: ToolStatus = "unknown"
                                err_text: str | None = None
                                out_text: str | None = None
                                started_at = _ms_to_iso(pr["time_created"])
                                ended_at = _ms_to_iso(pr["time_updated"])
                                duration_ms: int | None = None
                                child_sid: str | None = None

                                if isinstance(state, dict):
                                    inp = state.get("input")
                                    if isinstance(inp, dict):
                                        args_dict = dict(inp)
                                    ignore_all("Tool input preserved in args_json", inp)

                                    st_str = str(state.get("status") or "").lower()
                                    if st_str in ("completed", "ok", "success"):
                                        status = "ok"
                                    elif st_str in ("error", "failed"):
                                        status = "error"
                                        err_val = state.get("error") or state.get("output")
                                        err_text = str(err_val)[:500] if err_val else None
                                    elif st_str in ("pending", "running"):
                                        status = "pending"

                                    st_time = state.get("time")
                                    if isinstance(st_time, dict):
                                        s_ms = st_time.get("start")
                                        e_ms = st_time.get("end")
                                        if s_ms:
                                            started_at = _ms_to_iso(s_ms)
                                        if e_ms:
                                            ended_at = _ms_to_iso(e_ms)
                                        if isinstance(s_ms, (int, float)) and isinstance(e_ms, (int, float)):
                                            duration_ms = max(0, int(e_ms - s_ms))
                                        ignore("OpenCode tool timing auxiliary fields", st_time, "compacted")

                                    meta = state.get("metadata")
                                    if isinstance(meta, dict):
                                        csid = meta.get("sessionId")
                                        if isinstance(csid, str) and csid:
                                            child_sid = csid
                                        ignore_all("Tool state metadata beyond sessionId", meta)

                                    if include_outputs:
                                        out_text = cap_output(state.get("output"))

                                    ignore(
                                        "OpenCode tool state display/output fields",
                                        state,
                                        "output",
                                        "title",
                                        "error",
                                        "attachments",
                                    )

                                tool_seq += 1
                                call_id = f"{session_id}:call:{call_native}"
                                category, is_known = categorize_tool(t_name)
                                if tracker is not None and not is_known and not t_name.startswith("mcp__"):
                                    tracker.record_unknown("tool_name", t_name)

                                store.upsert_tool_call(
                                    ToolCallRecord(
                                        id=call_id,
                                        session_id=session_id,
                                        turn_id=current_turn_id,
                                        seq=tool_seq,
                                        native_id=call_native,
                                        tool_name=t_name,
                                        category=category,
                                        args_json=json.dumps(args_dict, ensure_ascii=False, sort_keys=True),
                                        args_summary=summarize_args(t_name, category, args_dict),
                                        status=status,
                                        error_text=err_text,
                                        output_text=out_text,
                                        started_at=started_at,
                                        ended_at=ended_at,
                                        duration_ms=duration_ms,
                                    )
                                )
                                if child_sid:
                                    subagent_links[child_sid] = (current_turn_id, call_id)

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

                            elif ptype == "text":
                                txt = pdata.get("text")
                                if isinstance(txt, str) and txt.strip() and not pdata.get("synthetic"):
                                    msg_seq += 1
                                    store.upsert_assistant_message(
                                        AssistantMessageRecord(
                                            id=f"{session_id}:msg:{msg_seq}",
                                            session_id=session_id,
                                            turn_id=current_turn_id,
                                            seq=msg_seq,
                                            after_tool_seq=tool_seq,
                                            native_id=str(pr["id"]),
                                            text=txt.strip(),
                                            created_at=_ms_to_iso(pr["time_created"]),
                                        )
                                    )
                                ignore("OpenCode assistant text part metadata", pdata, "time", "synthetic", "ignored", "metadata")

                            elif ptype == "reasoning":
                                if include_thinking:
                                    th_txt = cap_output(pdata.get("text"), max_chars=32_768)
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
                                                native_id=str(pr["id"]),
                                                text=th_txt.strip(),
                                                created_at=_ms_to_iso(pr["time_created"]),
                                            )
                                        )
                                ignore_all("OpenCode reasoning part metadata", pdata)

                            elif ptype == "compaction" or ptype in _IGNORED_PART_TYPES:
                                ignore_all("Non-tool assistant part", pdata)
                            else:
                                if tracker is not None and isinstance(ptype, str):
                                    tracker.record_unknown("part.type", ptype)
                                ignore_all("Unknown part type already reported", pdata)

                        if current_turn_id and mr["time_updated"]:
                            store.upsert_turn(
                                TurnRecord(
                                    id=current_turn_id,
                                    session_id=session_id,
                                    turn_index=turn_index,
                                    ended_at=_ms_to_iso(mr["time_updated"]),
                                )
                            )

                    if tracker is not None:
                        tracker.collect(mdata, f"message.{role or 'unknown'}")
                        for _, pdata in parsed_parts:
                            tracker.collect(pdata, f"part.{pdata.get('type') or 'unknown'}")

                if session_model:
                    store.upsert_session(
                        SessionRecord(
                            id=session_id,
                            harness=self.name,
                            native_id=native_sid,
                            source_id=source_id,
                            root_session_id=root_canonical_id,
                            parent_session_id=parent_session_id,
                            parent_turn_id=p_turn_id,
                            parent_tool_call_id=p_call_id,
                            agent_role=agent_role,
                            title=str(row["title"]) if row["title"] else None,
                            cwd=session_cwd,
                            model=session_model,
                            started_at=_ms_to_iso(row["time_created"]),
                            updated_at=_ms_to_iso(row["time_updated"]),
                        )
                    )

                parent_turn_times[session_id] = turn_times
                affected.append(session_id)

        return affected

    def _ingest_v2(
        self,
        conn: sqlite3.Connection,
        db_path: str,
        st: os.stat_result,
        native_sid: str,
        store: CanonicalStore,
        tracker: SchemaTracker | None,
    ) -> list[str]:
        """Minimal support for OpenCode V2 tables (`session_v2`, `session_message`, `session_part`)."""
        row = conn.execute(
            "SELECT * FROM session_v2 WHERE id = ?",
            (native_sid,),
        ).fetchone()
        if not row:
            return []

        session_id = f"{self.name}:{native_sid}"
        uri = f"{db_path}#v2:{native_sid}"
        source_id = f"{self.name}:{uri}"
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        keys = set(row.keys())
        cwd = str(row["directory"]) if "directory" in keys and row["directory"] else None

        with store.transaction():
            store.upsert_source(
                SourceRecord(
                    id=source_id,
                    harness=self.name,
                    uri=uri,
                    native_id=native_sid,
                    cursor_type="rowid",
                    cursor_value=str(row["time_updated"] if "time_updated" in keys else 0),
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
                    cwd=cwd,
                    title=str(row["title"]) if "title" in keys and row["title"] else None,
                    started_at=_ms_to_iso(row["time_created"]) if "time_created" in keys else None,
                    updated_at=_ms_to_iso(row["time_updated"]) if "time_updated" in keys else None,
                )
            )
        return [session_id]


def _open_readonly_sqlite(db_path: str) -> sqlite3.Connection:
    """Open SQLite read-only with short retry for active WAL writers."""
    uri = f"file:{db_path}?mode=ro"
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000;")
            return conn
        except sqlite3.OperationalError as exc:
            last_err = exc
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                time.sleep(0.05 * (attempt + 1))
                continue
            raise
    assert last_err is not None
    raise last_err


def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    return {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }


def _parse_uri(uri: str, fallback_native_id: str | None) -> tuple[str, str, str | None]:
    if "#" in uri:
        db_path, frag = uri.split("#", 1)
        if ":" in frag:
            ver, sid = frag.split(":", 1)
            return db_path, ver, sid
        return db_path, "v1", frag or fallback_native_id
    return uri, "v1", fallback_native_id


def _ms_to_iso(val: Any) -> str | None:
    if val is None:
        return None
    try:
        ms = float(val)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    # Distinguish seconds vs milliseconds
    secs = ms / 1000.0 if ms > 1e11 else ms
    return datetime.fromtimestamp(secs, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _match_turn_by_time(turn_times: list[tuple[str, int]], target_ms: int) -> str | None:
    matched: str | None = None
    for tid, t_ms in turn_times:
        if t_ms <= target_ms or matched is None:
            matched = tid
        else:
            break
    return matched
