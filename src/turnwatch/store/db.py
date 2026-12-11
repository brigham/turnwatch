"""Canonical SQLite store with WAL concurrency, FTS5, and idempotent upserts."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
import sqlite3

from turnwatch.models import (
    AssistantMessageRecord,
    FileAccessRecord,
    NetworkAccessRecord,
    SessionRecord,
    SourceRecord,
    ToolCallRecord,
    TurnRecord,
    UsageEventRecord,
)
from turnwatch.store.schema import CORE_DDL, FTS_DDL, SCHEMA_VERSION


class CanonicalStore:
    """Read/write handle to the canonical SQLite database (`:memory:` or file)."""

    def __init__(
        self,
        path: str | Path = ":memory:",
        *,
        enable_fts: bool = True,
        check_same_thread: bool = True,
    ) -> None:
        self.path = str(path)
        self.is_memory = self.path == ":memory:"
        if not self.is_memory:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)

        self.conn = sqlite3.connect(
            self.path,
            isolation_level=None,
            check_same_thread=check_same_thread,
        )
        self.conn.row_factory = sqlite3.Row
        self._in_tx = False
        self._configure(enable_fts=enable_fts)

    def _configure(self, *, enable_fts: bool) -> None:
        self.conn.execute("PRAGMA foreign_keys = ON;")
        if not self.is_memory:
            self.conn.execute("PRAGMA journal_mode = WAL;")
            self.conn.execute("PRAGMA synchronous = NORMAL;")
            self.conn.execute("PRAGMA busy_timeout = 5000;")
        self.conn.executescript(CORE_DDL)
        if enable_fts:
            self.conn.executescript(FTS_DDL)
        self.conn.execute(
            "INSERT OR IGNORE INTO schema_meta (key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION,),
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO schema_meta (key, value) VALUES ('format', 'turnwatch')"
        )

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> CanonicalStore:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        if self._in_tx:
            yield
            return
        self._in_tx = True
        self.conn.execute("BEGIN")
        try:
            yield
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        finally:
            self._in_tx = False

    # --- Sources / Watermarks ---

    def get_source(self, harness: str, uri: str) -> SourceRecord | None:
        row = self.conn.execute(
            "SELECT * FROM sources WHERE harness = ? AND uri = ?",
            (harness, uri),
        ).fetchone()
        return _row_to_source(row) if row else None

    def upsert_source(self, source: SourceRecord) -> None:
        self.conn.execute(
            """
            INSERT INTO sources (
                id, harness, uri, native_id, cursor_type, cursor_value,
                file_size, mtime_ns, last_ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                native_id = COALESCE(excluded.native_id, sources.native_id),
                cursor_type = excluded.cursor_type,
                cursor_value = excluded.cursor_value,
                file_size = excluded.file_size,
                mtime_ns = excluded.mtime_ns,
                last_ingested_at = excluded.last_ingested_at
            """,
            (
                source.id,
                source.harness,
                source.uri,
                source.native_id,
                source.cursor_type,
                source.cursor_value,
                source.file_size,
                source.mtime_ns,
                source.last_ingested_at,
            ),
        )

    # --- Entities ---

    def upsert_session(self, session: SessionRecord) -> None:
        self.conn.execute(
            """
            INSERT INTO sessions (
                id, harness, native_id, source_id, root_session_id,
                parent_session_id, parent_turn_id, parent_tool_call_id,
                agent_role, title, cwd, git_branch, model, permission_mode,
                started_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                source_id = excluded.source_id,
                root_session_id = excluded.root_session_id,
                parent_session_id = COALESCE(excluded.parent_session_id, sessions.parent_session_id),
                parent_turn_id = COALESCE(excluded.parent_turn_id, sessions.parent_turn_id),
                parent_tool_call_id = COALESCE(excluded.parent_tool_call_id, sessions.parent_tool_call_id),
                agent_role = CASE WHEN excluded.agent_role != 'main' THEN excluded.agent_role ELSE sessions.agent_role END,
                title = COALESCE(excluded.title, sessions.title),
                cwd = COALESCE(excluded.cwd, sessions.cwd),
                git_branch = COALESCE(excluded.git_branch, sessions.git_branch),
                model = COALESCE(excluded.model, sessions.model),
                permission_mode = COALESCE(excluded.permission_mode, sessions.permission_mode),
                started_at = COALESCE(sessions.started_at, excluded.started_at),
                updated_at = COALESCE(excluded.updated_at, sessions.updated_at)
            """,
            (
                session.id,
                session.harness,
                session.native_id,
                session.source_id,
                session.root_session_id,
                session.parent_session_id,
                session.parent_turn_id,
                session.parent_tool_call_id,
                session.agent_role,
                session.title,
                session.cwd,
                session.git_branch,
                session.model,
                session.permission_mode,
                session.started_at,
                session.updated_at,
            ),
        )

    def upsert_turn(self, turn: TurnRecord) -> None:
        self.conn.execute(
            """
            INSERT INTO turns (
                id, session_id, turn_index, native_id, prompt_text, metadata_json, started_at, ended_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                native_id = COALESCE(excluded.native_id, turns.native_id),
                prompt_text = CASE WHEN excluded.prompt_text != '' THEN excluded.prompt_text ELSE turns.prompt_text END,
                metadata_json = COALESCE(excluded.metadata_json, turns.metadata_json),
                started_at = COALESCE(turns.started_at, excluded.started_at),
                ended_at = COALESCE(excluded.ended_at, turns.ended_at)
            """,
            (
                turn.id,
                turn.session_id,
                turn.turn_index,
                turn.native_id,
                turn.prompt_text,
                turn.metadata_json,
                turn.started_at,
                turn.ended_at,
            ),
        )

    def upsert_tool_call(self, call: ToolCallRecord) -> None:
        self.conn.execute(
            """
            INSERT INTO tool_calls (
                id, session_id, turn_id, seq, native_id, tool_name, category,
                args_json, args_summary, status, error_text, output_text,
                sandboxed, permission_decision, permission_reason,
                started_at, ended_at, duration_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                turn_id = COALESCE(excluded.turn_id, tool_calls.turn_id),
                native_id = COALESCE(excluded.native_id, tool_calls.native_id),
                tool_name = excluded.tool_name,
                category = excluded.category,
                args_json = excluded.args_json,
                args_summary = excluded.args_summary,
                status = CASE WHEN excluded.status != 'unknown' THEN excluded.status ELSE tool_calls.status END,
                error_text = COALESCE(excluded.error_text, tool_calls.error_text),
                output_text = COALESCE(excluded.output_text, tool_calls.output_text),
                sandboxed = COALESCE(excluded.sandboxed, tool_calls.sandboxed),
                permission_decision = COALESCE(excluded.permission_decision, tool_calls.permission_decision),
                permission_reason = COALESCE(excluded.permission_reason, tool_calls.permission_reason),
                started_at = COALESCE(tool_calls.started_at, excluded.started_at),
                ended_at = COALESCE(excluded.ended_at, tool_calls.ended_at),
                duration_ms = COALESCE(excluded.duration_ms, tool_calls.duration_ms)
            """,
            (
                call.id,
                call.session_id,
                call.turn_id,
                call.seq,
                call.native_id,
                call.tool_name,
                call.category,
                call.args_json,
                call.args_summary,
                call.status,
                call.error_text,
                call.output_text,
                (1 if call.sandboxed else 0) if call.sandboxed is not None else None,
                call.permission_decision,
                call.permission_reason,
                call.started_at,
                call.ended_at,
                call.duration_ms,
            ),
        )

    def update_tool_call_result(
        self,
        session_id: str,
        native_id: str,
        *,
        status: str,
        error_text: str | None = None,
        output_text: str | None = None,
        sandboxed: bool | None = None,
        permission_decision: str | None = None,
        permission_reason: str | None = None,
        ended_at: str | None = None,
    ) -> ToolCallRecord | None:
        self.conn.execute(
            """
            UPDATE tool_calls
            SET status = ?,
                error_text = COALESCE(?, error_text),
                output_text = COALESCE(?, output_text),
                sandboxed = COALESCE(?, sandboxed),
                permission_decision = COALESCE(?, permission_decision),
                permission_reason = COALESCE(?, permission_reason),
                ended_at = COALESCE(?, ended_at)
            WHERE session_id = ? AND native_id = ?
            """,
            (
                status,
                error_text,
                output_text,
                (1 if sandboxed else 0) if sandboxed is not None else None,
                permission_decision,
                permission_reason,
                ended_at,
                session_id,
                native_id,
            ),
        )
        return self.get_tool_call_by_native_id(session_id, native_id)

    def reset_source_cursor(self, harness: str, uri: str) -> None:
        self.conn.execute(
            "UPDATE sources SET cursor_value = '0', file_size = -1, mtime_ns = -1 WHERE harness = ? AND uri = ?",
            (harness, uri),
        )

    def upsert_file_access(self, access: FileAccessRecord) -> None:
        self.conn.execute(
            """
            INSERT INTO file_accesses (
                id, tool_call_id, session_id, turn_id, path_raw, path_resolved,
                mode, is_glob, confidence
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                path_raw = excluded.path_raw,
                path_resolved = COALESCE(excluded.path_resolved, file_accesses.path_resolved),
                mode = excluded.mode,
                is_glob = excluded.is_glob,
                confidence = excluded.confidence
            """,
            (
                access.id,
                access.tool_call_id,
                access.session_id,
                access.turn_id,
                access.path_raw,
                access.path_resolved,
                access.mode,
                1 if access.is_glob else 0,
                access.confidence,
            ),
        )

    def upsert_network_access(self, access: NetworkAccessRecord) -> None:
        self.conn.execute(
            """
            INSERT INTO network_accesses (
                id, tool_call_id, session_id, turn_id, kind, url, domain, query, confidence
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                kind = excluded.kind,
                url = COALESCE(excluded.url, network_accesses.url),
                domain = COALESCE(excluded.domain, network_accesses.domain),
                query = COALESCE(excluded.query, network_accesses.query),
                confidence = excluded.confidence
            """,
            (
                access.id,
                access.tool_call_id,
                access.session_id,
                access.turn_id,
                access.kind,
                access.url,
                access.domain,
                access.query,
                access.confidence,
            ),
        )

    def upsert_assistant_message(self, msg: AssistantMessageRecord) -> None:
        self.conn.execute(
            """
            INSERT INTO assistant_messages (
                id, session_id, turn_id, seq, after_tool_seq, kind, native_id, phase, text, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                turn_id = COALESCE(excluded.turn_id, assistant_messages.turn_id),
                after_tool_seq = excluded.after_tool_seq,
                kind = excluded.kind,
                native_id = COALESCE(excluded.native_id, assistant_messages.native_id),
                phase = COALESCE(excluded.phase, assistant_messages.phase),
                text = excluded.text,
                created_at = COALESCE(assistant_messages.created_at, excluded.created_at)
            """,
            (
                msg.id,
                msg.session_id,
                msg.turn_id,
                msg.seq,
                msg.after_tool_seq,
                msg.kind,
                msg.native_id,
                msg.phase,
                msg.text,
                msg.created_at,
            ),
        )

    def upsert_usage_event(self, usage: UsageEventRecord) -> None:
        self.conn.execute(
            """
            INSERT INTO usage_events (
                id, session_id, turn_id, input_tokens, output_tokens,
                cache_read_tokens, cache_write_tokens, reasoning_tokens, cost_usd
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                turn_id = COALESCE(excluded.turn_id, usage_events.turn_id),
                input_tokens = MAX(excluded.input_tokens, usage_events.input_tokens),
                output_tokens = MAX(excluded.output_tokens, usage_events.output_tokens),
                cache_read_tokens = MAX(excluded.cache_read_tokens, usage_events.cache_read_tokens),
                cache_write_tokens = MAX(excluded.cache_write_tokens, usage_events.cache_write_tokens),
                reasoning_tokens = MAX(excluded.reasoning_tokens, usage_events.reasoning_tokens),
                cost_usd = COALESCE(excluded.cost_usd, usage_events.cost_usd)
            """,
            (
                usage.id,
                usage.session_id,
                usage.turn_id,
                usage.input_tokens,
                usage.output_tokens,
                usage.cache_read_tokens,
                usage.cache_write_tokens,
                usage.reasoning_tokens,
                usage.cost_usd,
            ),
        )

    # --- Queries ---

    def get_session(self, session_id: str) -> SessionRecord | None:
        row = self.conn.execute(
            "SELECT * FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        return _row_to_session(row) if row else None

    def list_sessions(
        self,
        *,
        harness: str | None = None,
        include_subagents: bool = False,
        limit: int = 20,
    ) -> list[SessionRecord]:
        clauses: list[str] = []
        params: list[object] = []
        if harness:
            clauses.append("harness = ?")
            params.append(harness)
        if not include_subagents:
            clauses.append("parent_session_id IS NULL")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = self.conn.execute(
            f"SELECT * FROM sessions {where} ORDER BY COALESCE(updated_at, started_at, '') DESC LIMIT ?",
            params,
        ).fetchall()
        return [_row_to_session(r) for r in rows]

    def get_turns(
        self,
        session_id: str,
        *,
        last_only: bool = False,
        turn_index: int | None = None,
    ) -> list[TurnRecord]:
        if turn_index is not None:
            rows = self.conn.execute(
                "SELECT * FROM turns WHERE session_id = ? AND turn_index = ?",
                (session_id, turn_index),
            ).fetchall()
        elif last_only:
            rows = self.conn.execute(
                "SELECT * FROM turns WHERE session_id = ? ORDER BY turn_index DESC LIMIT 1",
                (session_id,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM turns WHERE session_id = ? ORDER BY turn_index ASC",
                (session_id,),
            ).fetchall()
        return [_row_to_turn(r) for r in rows]

    def get_session_counters(self, session_id: str) -> tuple[int, int]:
        """Return (max_turn_index, max_tool_seq) for resuming incremental ingestion."""
        turn_row = self.conn.execute(
            "SELECT COALESCE(MAX(turn_index), 0) FROM turns WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        call_row = self.conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM tool_calls WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return int(turn_row[0]), int(call_row[0])

    def get_assistant_message_seq(self, session_id: str) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM assistant_messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return int(row[0])

    def get_tool_call_by_native_id(
        self, session_id: str, native_id: str
    ) -> ToolCallRecord | None:
        row = self.conn.execute(
            "SELECT * FROM tool_calls WHERE session_id = ? AND native_id = ?",
            (session_id, native_id),
        ).fetchone()
        return _row_to_tool_call(row) if row else None

    def get_descendant_sessions(self, turn_id: str) -> list[SessionRecord]:
        """Return all subagent sessions spawned (directly or transitively) by `turn_id`."""
        rows = self.conn.execute(
            """
            WITH RECURSIVE descendants AS (
                SELECT * FROM sessions WHERE parent_turn_id = ?
                UNION ALL
                SELECT s.* FROM sessions s
                JOIN descendants d ON s.parent_session_id = d.id
            )
            SELECT * FROM descendants ORDER BY COALESCE(started_at, ''), id
            """,
            (turn_id,),
        ).fetchall()
        return [_row_to_session(r) for r in rows]

    def get_tool_calls_for_turns(self, turn_ids: Sequence[str]) -> list[ToolCallRecord]:
        if not turn_ids:
            return []
        placeholders = ",".join("?" for _ in turn_ids)
        rows = self.conn.execute(
            f"SELECT * FROM tool_calls WHERE turn_id IN ({placeholders}) ORDER BY session_id, seq",
            list(turn_ids),
        ).fetchall()
        return [_row_to_tool_call(r) for r in rows]

    def get_tool_calls_for_sessions(self, session_ids: Sequence[str]) -> list[ToolCallRecord]:
        if not session_ids:
            return []
        placeholders = ",".join("?" for _ in session_ids)
        rows = self.conn.execute(
            f"SELECT * FROM tool_calls WHERE session_id IN ({placeholders}) ORDER BY session_id, seq",
            list(session_ids),
        ).fetchall()
        return [_row_to_tool_call(r) for r in rows]

    def get_file_accesses_for_calls(self, call_ids: Sequence[str]) -> list[FileAccessRecord]:
        if not call_ids:
            return []
        placeholders = ",".join("?" for _ in call_ids)
        rows = self.conn.execute(
            f"SELECT * FROM file_accesses WHERE tool_call_id IN ({placeholders}) ORDER BY id",
            list(call_ids),
        ).fetchall()
        return [_row_to_file_access(r) for r in rows]

    def get_network_accesses_for_calls(self, call_ids: Sequence[str]) -> list[NetworkAccessRecord]:
        if not call_ids:
            return []
        placeholders = ",".join("?" for _ in call_ids)
        rows = self.conn.execute(
            f"SELECT * FROM network_accesses WHERE tool_call_id IN ({placeholders}) ORDER BY id",
            list(call_ids),
        ).fetchall()
        return [_row_to_network_access(r) for r in rows]

    def get_assistant_messages_for_turns(self, turn_ids: Sequence[str]) -> list[AssistantMessageRecord]:
        if not turn_ids:
            return []
        placeholders = ",".join("?" for _ in turn_ids)
        rows = self.conn.execute(
            f"SELECT * FROM assistant_messages WHERE turn_id IN ({placeholders}) ORDER BY session_id, after_tool_seq, seq",
            list(turn_ids),
        ).fetchall()
        return [_row_to_assistant_message(r) for r in rows]

    def get_usage_events_for_turns(self, turn_ids: Sequence[str]) -> list[UsageEventRecord]:
        if not turn_ids:
            return []
        placeholders = ",".join("?" for _ in turn_ids)
        rows = self.conn.execute(
            f"SELECT * FROM usage_events WHERE turn_id IN ({placeholders})",
            list(turn_ids),
        ).fetchall()
        return [_row_to_usage_event(r) for r in rows]

    def get_usage_events_for_sessions(self, session_ids: Sequence[str]) -> list[UsageEventRecord]:
        if not session_ids:
            return []
        placeholders = ",".join("?" for _ in session_ids)
        rows = self.conn.execute(
            f"SELECT * FROM usage_events WHERE session_id IN ({placeholders})",
            list(session_ids),
        ).fetchall()
        return [_row_to_usage_event(r) for r in rows]

    # --- FTS5 Search ---

    def search_network_queries(self, fts_query: str) -> list[NetworkAccessRecord]:
        rows = self.conn.execute(
            """
            SELECT na.* FROM network_accesses na
            JOIN network_accesses_fts fts ON na.rowid = fts.rowid
            WHERE network_accesses_fts MATCH ?
            ORDER BY na.id
            """,
            (fts_query,),
        ).fetchall()
        return [_row_to_network_access(r) for r in rows]

    def search_tool_calls(self, fts_query: str) -> list[ToolCallRecord]:
        rows = self.conn.execute(
            """
            SELECT tc.* FROM tool_calls tc
            JOIN tool_calls_fts fts ON tc.rowid = fts.rowid
            WHERE tool_calls_fts MATCH ?
            ORDER BY tc.session_id, tc.seq
            """,
            (fts_query,),
        ).fetchall()
        return [_row_to_tool_call(r) for r in rows]

    def search_assistant_messages(
        self,
        fts_query: str,
        *,
        kind: str | None = None,
    ) -> list[AssistantMessageRecord]:
        if kind is not None:
            rows = self.conn.execute(
                """
                SELECT am.* FROM assistant_messages am
                JOIN assistant_messages_fts fts ON am.rowid = fts.rowid
                WHERE assistant_messages_fts MATCH ? AND am.kind = ?
                ORDER BY am.session_id, am.seq
                """,
                (fts_query, kind),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT am.* FROM assistant_messages am
                JOIN assistant_messages_fts fts ON am.rowid = fts.rowid
                WHERE assistant_messages_fts MATCH ?
                ORDER BY am.session_id, am.seq
                """,
                (fts_query,),
            ).fetchall()
        return [_row_to_assistant_message(r) for r in rows]


def _row_to_source(r: sqlite3.Row) -> SourceRecord:
    return SourceRecord(
        id=r["id"],
        harness=r["harness"],
        uri=r["uri"],
        native_id=r["native_id"],
        cursor_type=r["cursor_type"],
        cursor_value=r["cursor_value"],
        file_size=r["file_size"],
        mtime_ns=r["mtime_ns"],
        last_ingested_at=r["last_ingested_at"],
    )


def _row_to_session(r: sqlite3.Row) -> SessionRecord:
    return SessionRecord(
        id=r["id"],
        harness=r["harness"],
        native_id=r["native_id"],
        source_id=r["source_id"],
        root_session_id=r["root_session_id"],
        parent_session_id=r["parent_session_id"],
        parent_turn_id=r["parent_turn_id"],
        parent_tool_call_id=r["parent_tool_call_id"],
        agent_role=r["agent_role"],
        title=r["title"],
        cwd=r["cwd"],
        git_branch=r["git_branch"],
        model=r["model"],
        permission_mode=r["permission_mode"],
        started_at=r["started_at"],
        updated_at=r["updated_at"],
    )


def _row_to_turn(r: sqlite3.Row) -> TurnRecord:
    return TurnRecord(
        id=r["id"],
        session_id=r["session_id"],
        turn_index=r["turn_index"],
        native_id=r["native_id"],
        prompt_text=r["prompt_text"],
        metadata_json=r["metadata_json"],
        started_at=r["started_at"],
        ended_at=r["ended_at"],
    )


def _row_to_tool_call(r: sqlite3.Row) -> ToolCallRecord:
    return ToolCallRecord(
        id=r["id"],
        session_id=r["session_id"],
        turn_id=r["turn_id"],
        seq=r["seq"],
        native_id=r["native_id"],
        tool_name=r["tool_name"],
        category=r["category"],
        args_json=r["args_json"],
        args_summary=r["args_summary"],
        status=r["status"],
        error_text=r["error_text"],
        output_text=r["output_text"],
        sandboxed=bool(r["sandboxed"]) if r["sandboxed"] is not None else None,
        permission_decision=r["permission_decision"],
        permission_reason=r["permission_reason"],
        started_at=r["started_at"],
        ended_at=r["ended_at"],
        duration_ms=r["duration_ms"],
    )


def _row_to_file_access(r: sqlite3.Row) -> FileAccessRecord:
    return FileAccessRecord(
        id=r["id"],
        tool_call_id=r["tool_call_id"],
        session_id=r["session_id"],
        turn_id=r["turn_id"],
        path_raw=r["path_raw"],
        path_resolved=r["path_resolved"],
        mode=r["mode"],
        is_glob=bool(r["is_glob"]),
        confidence=r["confidence"],
    )


def _row_to_network_access(r: sqlite3.Row) -> NetworkAccessRecord:
    return NetworkAccessRecord(
        id=r["id"],
        tool_call_id=r["tool_call_id"],
        session_id=r["session_id"],
        turn_id=r["turn_id"],
        kind=r["kind"],
        url=r["url"],
        domain=r["domain"],
        query=r["query"],
        confidence=r["confidence"],
    )


def _row_to_assistant_message(r: sqlite3.Row) -> AssistantMessageRecord:
    return AssistantMessageRecord(
        id=r["id"],
        session_id=r["session_id"],
        turn_id=r["turn_id"],
        seq=r["seq"],
        after_tool_seq=r["after_tool_seq"],
        kind=r["kind"],
        native_id=r["native_id"],
        phase=r["phase"],
        text=r["text"],
        created_at=r["created_at"],
    )


def _row_to_usage_event(r: sqlite3.Row) -> UsageEventRecord:
    return UsageEventRecord(
        id=r["id"],
        session_id=r["session_id"],
        turn_id=r["turn_id"],
        input_tokens=int(r["input_tokens"] or 0),
        output_tokens=int(r["output_tokens"] or 0),
        cache_read_tokens=int(r["cache_read_tokens"] or 0),
        cache_write_tokens=int(r["cache_write_tokens"] or 0),
        reasoning_tokens=int(r["reasoning_tokens"] or 0),
        cost_usd=float(r["cost_usd"]) if r["cost_usd"] is not None else None,
    )
