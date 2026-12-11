"""SQLite DDL for the turnwatch canonical schema (v1)."""

SCHEMA_VERSION = "1"

CORE_DDL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sources (
    id               TEXT PRIMARY KEY,
    harness          TEXT NOT NULL,
    uri              TEXT NOT NULL,
    native_id        TEXT,
    cursor_type      TEXT NOT NULL CHECK (cursor_type IN ('byte_offset', 'rowid', 'mtime_hash', 'seq')),
    cursor_value     TEXT NOT NULL DEFAULT '0',
    file_size        INTEGER,
    mtime_ns         INTEGER,
    last_ingested_at TEXT NOT NULL,
    UNIQUE (harness, uri)
);

CREATE TABLE IF NOT EXISTS sessions (
    id                   TEXT PRIMARY KEY,
    harness              TEXT NOT NULL,
    native_id            TEXT NOT NULL,
    source_id            TEXT NOT NULL REFERENCES sources(id),
    root_session_id      TEXT NOT NULL,
    parent_session_id    TEXT,
    parent_turn_id       TEXT,
    parent_tool_call_id  TEXT,
    agent_role           TEXT NOT NULL DEFAULT 'main',
    title                TEXT,
    cwd                  TEXT,
    git_branch           TEXT,
    model                TEXT,
    permission_mode      TEXT,
    started_at           TEXT,
    updated_at           TEXT,
    UNIQUE (harness, native_id)
);

CREATE TABLE IF NOT EXISTS turns (
    id            TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_index    INTEGER NOT NULL,
    native_id     TEXT,
    prompt_text   TEXT NOT NULL DEFAULT '',
    metadata_json TEXT,
    started_at    TEXT,
    ended_at      TEXT,
    UNIQUE (session_id, turn_index)
);

CREATE TABLE IF NOT EXISTS tool_calls (
    id            TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_id       TEXT REFERENCES turns(id) ON DELETE CASCADE,
    seq           INTEGER NOT NULL,
    native_id     TEXT,
    tool_name     TEXT NOT NULL,
    category      TEXT NOT NULL CHECK (category IN (
                      'file_read', 'file_write', 'file_search',
                      'shell', 'web_search', 'web_fetch',
                      'subagent', 'other'
                  )),
    args_json     TEXT NOT NULL DEFAULT '{}',
    args_summary  TEXT NOT NULL DEFAULT '',
    status               TEXT NOT NULL DEFAULT 'unknown' CHECK (status IN ('pending', 'ok', 'error', 'unknown')),
    error_text           TEXT,
    output_text          TEXT,
    sandboxed            INTEGER,
    permission_decision  TEXT,
    permission_reason    TEXT,
    started_at           TEXT,
    ended_at      TEXT,
    duration_ms   INTEGER,
    UNIQUE (session_id, seq)
);

CREATE TABLE IF NOT EXISTS file_accesses (
    id            TEXT PRIMARY KEY,
    tool_call_id  TEXT NOT NULL REFERENCES tool_calls(id) ON DELETE CASCADE,
    session_id    TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_id       TEXT REFERENCES turns(id) ON DELETE CASCADE,
    path_raw      TEXT NOT NULL,
    path_resolved TEXT,
    mode          TEXT NOT NULL CHECK (mode IN ('read', 'write', 'create', 'delete', 'rename', 'list', 'search')),
    is_glob       INTEGER NOT NULL DEFAULT 0,
    confidence    TEXT NOT NULL DEFAULT 'exact' CHECK (confidence IN ('exact', 'inferred'))
);

CREATE TABLE IF NOT EXISTS network_accesses (
    id            TEXT PRIMARY KEY,
    tool_call_id  TEXT NOT NULL REFERENCES tool_calls(id) ON DELETE CASCADE,
    session_id    TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_id       TEXT REFERENCES turns(id) ON DELETE CASCADE,
    kind          TEXT NOT NULL CHECK (kind IN ('web_search', 'web_fetch', 'other')),
    url           TEXT,
    domain        TEXT,
    query         TEXT,
    confidence    TEXT NOT NULL DEFAULT 'exact' CHECK (confidence IN ('exact', 'inferred'))
);

CREATE TABLE IF NOT EXISTS assistant_messages (
    id             TEXT PRIMARY KEY,
    session_id     TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_id        TEXT REFERENCES turns(id) ON DELETE CASCADE,
    seq            INTEGER NOT NULL,
    after_tool_seq INTEGER NOT NULL DEFAULT 0,
    kind           TEXT NOT NULL DEFAULT 'response' CHECK (kind IN ('response', 'thinking')),
    native_id      TEXT,
    phase          TEXT,
    text           TEXT NOT NULL,
    created_at     TEXT,
    UNIQUE (session_id, seq)
);

CREATE TABLE IF NOT EXISTS usage_events (
    id                 TEXT PRIMARY KEY,
    session_id         TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_id            TEXT REFERENCES turns(id) ON DELETE CASCADE,
    input_tokens       INTEGER NOT NULL DEFAULT 0,
    output_tokens      INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens   INTEGER NOT NULL DEFAULT 0,
    cost_usd           REAL
);

CREATE INDEX IF NOT EXISTS idx_sessions_updated     ON sessions(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_root        ON sessions(root_session_id);
CREATE INDEX IF NOT EXISTS idx_sessions_parent_turn ON sessions(parent_turn_id);

CREATE INDEX IF NOT EXISTS idx_turns_session        ON turns(session_id, turn_index);

CREATE INDEX IF NOT EXISTS idx_tool_calls_turn      ON tool_calls(turn_id, seq);
CREATE INDEX IF NOT EXISTS idx_tool_calls_session   ON tool_calls(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_tool_calls_native    ON tool_calls(session_id, native_id);
CREATE INDEX IF NOT EXISTS idx_tool_calls_category  ON tool_calls(category);
CREATE INDEX IF NOT EXISTS idx_tool_calls_name      ON tool_calls(tool_name);

CREATE INDEX IF NOT EXISTS idx_file_accesses_turn   ON file_accesses(turn_id);
CREATE INDEX IF NOT EXISTS idx_file_accesses_path   ON file_accesses(path_resolved);
CREATE INDEX IF NOT EXISTS idx_file_accesses_mode   ON file_accesses(mode);

CREATE INDEX IF NOT EXISTS idx_net_accesses_turn    ON network_accesses(turn_id);
CREATE INDEX IF NOT EXISTS idx_net_accesses_domain  ON network_accesses(domain);
CREATE INDEX IF NOT EXISTS idx_net_accesses_kind    ON network_accesses(kind);

CREATE INDEX IF NOT EXISTS idx_asst_msgs_turn       ON assistant_messages(turn_id, after_tool_seq, seq);
CREATE INDEX IF NOT EXISTS idx_asst_msgs_session    ON assistant_messages(session_id, seq);

CREATE INDEX IF NOT EXISTS idx_usage_events_turn    ON usage_events(turn_id);
CREATE INDEX IF NOT EXISTS idx_usage_events_session ON usage_events(session_id);
"""

FTS_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
    prompt_text,
    content='turns',
    content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS turns_fts_ai AFTER INSERT ON turns BEGIN
    INSERT INTO turns_fts(rowid, prompt_text) VALUES (new.rowid, new.prompt_text);
END;
CREATE TRIGGER IF NOT EXISTS turns_fts_ad AFTER DELETE ON turns BEGIN
    INSERT INTO turns_fts(turns_fts, rowid, prompt_text) VALUES ('delete', old.rowid, old.prompt_text);
END;
CREATE TRIGGER IF NOT EXISTS turns_fts_au AFTER UPDATE ON turns BEGIN
    INSERT INTO turns_fts(turns_fts, rowid, prompt_text) VALUES ('delete', old.rowid, old.prompt_text);
    INSERT INTO turns_fts(rowid, prompt_text) VALUES (new.rowid, new.prompt_text);
END;

CREATE VIRTUAL TABLE IF NOT EXISTS tool_calls_fts USING fts5(
    tool_name,
    args_summary,
    args_json,
    output_text,
    content='tool_calls',
    content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS tool_calls_fts_ai AFTER INSERT ON tool_calls BEGIN
    INSERT INTO tool_calls_fts(rowid, tool_name, args_summary, args_json, output_text)
    VALUES (new.rowid, new.tool_name, new.args_summary, new.args_json, COALESCE(new.output_text, ''));
END;
CREATE TRIGGER IF NOT EXISTS tool_calls_fts_ad AFTER DELETE ON tool_calls BEGIN
    INSERT INTO tool_calls_fts(tool_calls_fts, rowid, tool_name, args_summary, args_json, output_text)
    VALUES ('delete', old.rowid, old.tool_name, old.args_summary, old.args_json, COALESCE(old.output_text, ''));
END;
CREATE TRIGGER IF NOT EXISTS tool_calls_fts_au AFTER UPDATE ON tool_calls BEGIN
    INSERT INTO tool_calls_fts(tool_calls_fts, rowid, tool_name, args_summary, args_json, output_text)
    VALUES ('delete', old.rowid, old.tool_name, old.args_summary, old.args_json, COALESCE(old.output_text, ''));
    INSERT INTO tool_calls_fts(rowid, tool_name, args_summary, args_json, output_text)
    VALUES (new.rowid, new.tool_name, new.args_summary, new.args_json, COALESCE(new.output_text, ''));
END;

CREATE VIRTUAL TABLE IF NOT EXISTS network_accesses_fts USING fts5(
    query,
    url,
    domain,
    content='network_accesses',
    content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS network_accesses_fts_ai AFTER INSERT ON network_accesses BEGIN
    INSERT INTO network_accesses_fts(rowid, query, url, domain)
    VALUES (new.rowid, COALESCE(new.query, ''), COALESCE(new.url, ''), COALESCE(new.domain, ''));
END;
CREATE TRIGGER IF NOT EXISTS network_accesses_fts_ad AFTER DELETE ON network_accesses BEGIN
    INSERT INTO network_accesses_fts(network_accesses_fts, rowid, query, url, domain)
    VALUES ('delete', old.rowid, COALESCE(old.query, ''), COALESCE(old.url, ''), COALESCE(old.domain, ''));
END;
CREATE TRIGGER IF NOT EXISTS network_accesses_fts_au AFTER UPDATE ON network_accesses BEGIN
    INSERT INTO network_accesses_fts(network_accesses_fts, rowid, query, url, domain)
    VALUES ('delete', old.rowid, COALESCE(old.query, ''), COALESCE(old.url, ''), COALESCE(old.domain, ''));
    INSERT INTO network_accesses_fts(rowid, query, url, domain)
    VALUES (new.rowid, COALESCE(new.query, ''), COALESCE(new.url, ''), COALESCE(new.domain, ''));
END;

CREATE VIRTUAL TABLE IF NOT EXISTS assistant_messages_fts USING fts5(
    text,
    content='assistant_messages',
    content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS assistant_messages_fts_ai AFTER INSERT ON assistant_messages BEGIN
    INSERT INTO assistant_messages_fts(rowid, text) VALUES (new.rowid, new.text);
END;
CREATE TRIGGER IF NOT EXISTS assistant_messages_fts_ad AFTER DELETE ON assistant_messages BEGIN
    INSERT INTO assistant_messages_fts(assistant_messages_fts, rowid, text) VALUES ('delete', old.rowid, old.text);
END;
CREATE TRIGGER IF NOT EXISTS assistant_messages_fts_au AFTER UPDATE ON assistant_messages BEGIN
    INSERT INTO assistant_messages_fts(assistant_messages_fts, rowid, text) VALUES ('delete', old.rowid, old.text);
    INSERT INTO assistant_messages_fts(rowid, text) VALUES (new.rowid, new.text);
END;
"""
