# Canonical Format Specification (v1)

This document defines the canonical data model for **turnwatch**:
1. **SQLite schema** (primary store: supports `:memory:` for one-off CLI runs and file-backed WAL mode for caching, cross-session querying, and future real-time visualization).
2. **JSON export schema** (interchange format for scripts, `jq`, and external tools that don't want to integrate with SQLite).

---

## 1. Design Principles

- **Two-layer model:**
  - *Structural tables* (`sources`, `sessions`, `turns`, `tool_calls`) preserve harness events losslessly.
  - *Derived audit tables* (`file_accesses`, `network_accesses`) normalize paths, read/write modes, URLs, domains, and search queries so analysis is harness-agnostic and SQL-indexable.
- **Policy at query time, not ingest time:** Out-of-bounds (OOB) flags for paths, network domains, and search strings are evaluated against the active policy (`--root`, path allowlists, domain allowlists, search blocklists/filters) when auditing—so changing rules never requires re-ingesting logs.
- **Idempotent incremental ingestion:** Every record uses a deterministic ID so translators can tail active sessions, apply in-place patches (e.g., Gemini `message_update`, OpenCode `part` updates), and upsert safely without duplicating rows.
- **Subagent fidelity + roll-up:** Every subagent is stored as its own `sessions` row linked to the parent session, turn, and spawning tool call—enabling both independent inspection and rolled-up turn audits (default, including `--last`).

---

## 2. SQLite Schema

### Pragmas
When opening a file-backed canonical DB:
```sql
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;
```
For `:memory:` runs, only `PRAGMA foreign_keys = ON;` is required.

### Core Tables

```sql
-- Schema version & metadata
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- Seed: ('schema_version', '1'), ('format', 'turnwatch')

-- Per-source ingestion watermarks for incremental / real-time tailing
CREATE TABLE IF NOT EXISTS sources (
    id               TEXT PRIMARY KEY,          -- deterministic: "{harness}:{canonical_path_or_uri}"
    harness          TEXT NOT NULL,             -- 'claude' | 'codex' | 'gemini' | 'opencode' | 'antigravity' | 'grok'
    uri              TEXT NOT NULL,             -- absolute file path (or sqlite table URI, e.g. '.../opencode.db#v1')
    native_id        TEXT,                      -- optional harness-native source identifier (e.g. session UUID, project hash)
    cursor_type      TEXT NOT NULL CHECK (cursor_type IN ('byte_offset', 'rowid', 'mtime_hash', 'seq')),
    cursor_value     TEXT NOT NULL DEFAULT '0', -- byte offset, last rowid, sha256/mtime token, or seq
    file_size        INTEGER,
    mtime_ns         INTEGER,
    last_ingested_at TEXT NOT NULL,             -- ISO-8601 UTC
    UNIQUE (harness, uri)
);

-- Top-level and subagent sessions
CREATE TABLE IF NOT EXISTS sessions (
    id                   TEXT PRIMARY KEY,      -- "{harness}:{native_session_id}"
    harness              TEXT NOT NULL,
    native_id            TEXT NOT NULL,
    source_id            TEXT NOT NULL REFERENCES sources(id),
    root_session_id      TEXT NOT NULL,         -- self.id for top-level sessions; top ancestor for subagents
    parent_session_id    TEXT,                  -- logical FK to sessions(id) (allows standalone subagent ingestion)
    parent_turn_id       TEXT,                  -- FK to turns(id) (logical; avoids circular FK on insert)
    parent_tool_call_id  TEXT,                  -- FK to tool_calls(id) that spawned this subagent
    agent_role           TEXT NOT NULL DEFAULT 'main', -- 'main' | 'subagent' | harness-specific role
    title                TEXT,
    cwd                  TEXT,                  -- normalized workspace path if known; NULL if harness omits (e.g. Antigravity)
    git_branch           TEXT,
    model                TEXT,
    permission_mode      TEXT,                  -- harness permission/sandbox policy (e.g. 'acceptEdits', 'on-request')
    started_at           TEXT,                  -- ISO-8601 UTC
    updated_at           TEXT,                  -- ISO-8601 UTC
    UNIQUE (harness, native_id)
);

-- Human turns within a session
CREATE TABLE IF NOT EXISTS turns (
    id            TEXT PRIMARY KEY,             -- "{session_id}:turn:{turn_index}"
    session_id    TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_index    INTEGER NOT NULL,             -- 1-based monotonic human turn number within session
    native_id     TEXT,                         -- harness message/prompt ID if available
    prompt_text   TEXT NOT NULL DEFAULT '',     -- raw human prompt text (non-tool_result, non-compaction)
    metadata_json TEXT,                         -- optional JSON object for harness-attached turn metadata/settings
    started_at    TEXT,
    ended_at      TEXT,
    UNIQUE (session_id, turn_index)
);

-- Tool invocations (1 row per tool call, updated when its result arrives)
CREATE TABLE IF NOT EXISTS tool_calls (
    id            TEXT PRIMARY KEY,             -- "{session_id}:call:{native_call_id_or_seq}"
    session_id    TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_id       TEXT REFERENCES turns(id) ON DELETE CASCADE,
    seq           INTEGER NOT NULL,             -- 1-based monotonic order within session
    native_id     TEXT,                         -- tool_use.id / call_id / positional key
    tool_name     TEXT NOT NULL,                -- raw harness tool name (e.g. 'Read', 'Bash', 'apply_patch')
    category      TEXT NOT NULL CHECK (category IN (
                      'file_read', 'file_write', 'file_search',
                      'shell', 'web_search', 'web_fetch',
                      'subagent', 'other'
                  )),
    args_json     TEXT NOT NULL DEFAULT '{}',   -- parsed JSON object (after unwrapping double-encoded strings)
    args_summary  TEXT NOT NULL DEFAULT '',     -- deterministic 1-line summary (path, command, query, URL)
    status               TEXT NOT NULL DEFAULT 'unknown' CHECK (status IN ('pending', 'ok', 'error', 'unknown')),
    error_text           TEXT,
    output_text          TEXT,                  -- optional tool result output (only populated with --include-outputs)
    sandboxed            INTEGER,               -- nullable boolean: 1=sandboxed, 0=unsandboxed/escalated, NULL=unknown
    permission_decision  TEXT,                  -- nullable: 'allowed' | 'denied' | 'escalated' | 'auto' | raw value
    permission_reason    TEXT,                  -- optional justification or decision source
    started_at           TEXT,
    ended_at      TEXT,
    duration_ms   INTEGER,
    UNIQUE (session_id, seq)
);

-- Agent text responses (and optional thinking blocks with --include-thinking) interleaved with tool calls
CREATE TABLE IF NOT EXISTS assistant_messages (
    id             TEXT PRIMARY KEY,            -- "{session_id}:msg:{seq}"
    session_id     TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_id        TEXT REFERENCES turns(id) ON DELETE CASCADE,
    seq            INTEGER NOT NULL,            -- 1-based monotonic assistant message counter per session
    after_tool_seq INTEGER NOT NULL DEFAULT 0,  -- session tool_seq at emission time (for exact interleaving)
    kind           TEXT NOT NULL DEFAULT 'response' CHECK (kind IN ('response', 'thinking')),
    native_id      TEXT,                        -- harness message ID if available
    phase          TEXT,                        -- optional: e.g. 'commentary' | 'final_answer'
    text           TEXT NOT NULL,
    created_at     TEXT,
    UNIQUE (session_id, seq)
);

-- Per-API-call token & cost records (deduplicated by native message/response ID for idempotent tailing)
CREATE TABLE IF NOT EXISTS usage_events (
    id                 TEXT PRIMARY KEY,        -- "{session_id}:usage:{native_msg_or_step_id}"
    session_id         TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_id            TEXT REFERENCES turns(id) ON DELETE CASCADE,
    input_tokens       INTEGER NOT NULL DEFAULT 0,
    output_tokens      INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens   INTEGER NOT NULL DEFAULT 0,
    cost_usd           REAL
);

-- Normalized file/directory accesses extracted from file tools & patches
-- (MVP: shell tool calls are NOT parsed into this table)
CREATE TABLE IF NOT EXISTS file_accesses (
    id            TEXT PRIMARY KEY,             -- "{tool_call_id}:file:{ordinal}"
    tool_call_id  TEXT NOT NULL REFERENCES tool_calls(id) ON DELETE CASCADE,
    session_id    TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_id       TEXT REFERENCES turns(id) ON DELETE CASCADE,
    path_raw      TEXT NOT NULL,                -- verbatim path or pattern from tool args / patch header
    path_resolved TEXT,                         -- realpath/normpath if absolute or cwd known; NULL if unresolved relative
    mode          TEXT NOT NULL CHECK (mode IN ('read', 'write', 'create', 'delete', 'rename', 'list', 'search')),
    is_glob       INTEGER NOT NULL DEFAULT 0,   -- 1 if path_raw is a glob/search pattern
    confidence    TEXT NOT NULL DEFAULT 'exact' CHECK (confidence IN ('exact', 'inferred'))
);

-- Normalized external network calls (URL fetches and web searches)
CREATE TABLE IF NOT EXISTS network_accesses (
    id            TEXT PRIMARY KEY,             -- "{tool_call_id}:net:{ordinal}"
    tool_call_id  TEXT NOT NULL REFERENCES tool_calls(id) ON DELETE CASCADE,
    session_id    TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_id       TEXT REFERENCES turns(id) ON DELETE CASCADE,
    kind          TEXT NOT NULL CHECK (kind IN ('web_search', 'web_fetch', 'other')),
    url           TEXT,                         -- full URL for web_fetch (nullable for web_search)
    domain        TEXT,                         -- lowercased hostname (from url or explicit search domain filter)
    query         TEXT,                         -- verbatim search string for web_search (used for cheating detection)
    confidence    TEXT NOT NULL DEFAULT 'exact' CHECK (confidence IN ('exact', 'inferred'))
);
```

### Indexes

```sql
CREATE INDEX IF NOT EXISTS idx_sessions_updated     ON sessions(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_root        ON sessions(root_session_id);
CREATE INDEX IF NOT EXISTS idx_sessions_parent_turn ON sessions(parent_turn_id);

CREATE INDEX IF NOT EXISTS idx_turns_session        ON turns(session_id, turn_index);

CREATE INDEX IF NOT EXISTS idx_tool_calls_turn      ON tool_calls(turn_id, seq);
CREATE INDEX IF NOT EXISTS idx_tool_calls_session   ON tool_calls(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_tool_calls_category  ON tool_calls(category);
CREATE INDEX IF NOT EXISTS idx_tool_calls_name      ON tool_calls(tool_name);

CREATE INDEX IF NOT EXISTS idx_file_accesses_turn   ON file_accesses(turn_id);
CREATE INDEX IF NOT EXISTS idx_file_accesses_path   ON file_accesses(path_resolved);
CREATE INDEX IF NOT EXISTS idx_file_accesses_mode   ON file_accesses(mode);

CREATE INDEX IF NOT EXISTS idx_net_accesses_turn    ON network_accesses(turn_id);
CREATE INDEX IF NOT EXISTS idx_net_accesses_domain  ON network_accesses(domain);
CREATE INDEX IF NOT EXISTS idx_net_accesses_kind    ON network_accesses(kind);
```

### Full-Text Search (FTS5)

External-content FTS5 tables avoid duplicating data while giving fast search over prompts, tool arguments, and search queries (e.g., for cheating detection across sessions):

```sql
CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
    prompt_text,
    content='turns',
    content_rowid='rowid'
);

CREATE VIRTUAL TABLE IF NOT EXISTS tool_calls_fts USING fts5(
    tool_name,
    args_summary,
    args_json,
    output_text,
    content='tool_calls',
    content_rowid='rowid'
);

CREATE VIRTUAL TABLE IF NOT EXISTS network_accesses_fts USING fts5(
    query,
    url,
    domain,
    content='network_accesses',
    content_rowid='rowid'
);

CREATE VIRTUAL TABLE IF NOT EXISTS assistant_messages_fts USING fts5(
    text,
    content='assistant_messages',
    content_rowid='rowid'
);
```

Standard SQLite `AFTER INSERT` / `AFTER UPDATE` / `AFTER DELETE` triggers keep each FTS table synchronized with its base table. (For `:memory:` one-off runs that don't run FTS queries, FTS triggers can optionally be skipped if benchmarks show noticeable overhead on very large sessions.)

---

## 3. Incremental Ingestion & Real-Time Semantics

Each harness translator implements a common incremental interface:
1. Read `sources` row for `(harness, uri)` to get the previous `(cursor_type, cursor_value, file_size, mtime_ns)`.
2. **Short-circuit** if `mtime_ns` and `file_size` are unchanged.
3. **Read delta:**
   - **Append-only JSONL** (Claude Code, Codex, Antigravity, Grok): if `file_size >= int(cursor_value)`, seek to `byte_offset` and read new complete lines (ignoring a trailing partial line without `\n` so we never choke on an active writer). If `file_size < cursor_value` (file truncated/rewritten), reset cursor to `0`.
   - **SQLite** (OpenCode): open with `file:<path>?mode=ro` (with short retry on `SQLITE_BUSY`); query rows where `time_updated > cursor_value` (or `rowid > cursor_value`).
   - **Patched JSON / JSONL** (Gemini CLI): append-only `.jsonl` tails by `byte_offset` and applies `message_update` records via upsert; rewritten `.json` files re-parse on `mtime_ns` change and upsert by native ID.
4. **Idempotent upsert** inside a single SQLite transaction:
   - `INSERT INTO ... ON CONFLICT(id) DO UPDATE SET ...` for `sessions`, `turns`, `tool_calls`, `file_accesses`, `network_accesses`.
   - Advance `sources.cursor_value` in the same transaction so the cursor and ingested rows are always atomic.

Because WAL mode allows concurrent readers, a future real-time visualizer can poll/watch the SQLite DB (or subscribe to the ingester's delta events) without blocking writes or re-parsing raw logs.

---

## 4. Subagent Roll-Up Semantics

- **Default (rolled-up):** Auditing a session or turn (`--last`) collects the target turn `T` plus all descendant subagent sessions linked via `parent_turn_id = T.id` (and recursively any subagents spawned by those subagents).
  - Tool counts, file accesses, OOB paths, and network calls aggregate across the parent turn and its spawned subagents, while preserving attribution (`session_id`, `agent_role`) so the user can see *which* subagent performed each action.
- **Isolated (`--no-rollup` or auditing a specific subagent session ID):** Queries only `WHERE session_id = ?`.

---

## 5. OOB & Cheating-Detection Policy Model

Policies are evaluated deterministically against the normalized tables at query/report time:

### Path OOB Rules
1. **Root resolution:** Use `--root <path>` if provided; otherwise use `sessions.cwd`.
2. **Missing root guard:** If OOB path checking is enabled and neither `--root` nor `sessions.cwd` is available (e.g., Antigravity without `--root`), fail fast with a clear error requiring `--root`.
3. **Evaluation:**
   - Resolve `root` via `os.path.realpath`.
   - For each `file_accesses` row, resolve `path_resolved` (if relative, join with `root` first, then `realpath` / `normpath`).
   - A path is **in-bounds** if it is inside `root` OR inside any configured external path allowlist entry (default allowlist: `/tmp`, `/private/tmp`, OS temp dir, and harness-specific metadata dirs if enabled—fully customizable via config/CLI).
   - Otherwise, flag as **OOB**.

### Network OOB & Search Cheating-Detection Rules
1. **URL / domain allowlists (`web_fetch` and `web_search` with domain):**
   - **Default built-in allowlist (`package-managers`):** `pypi.org`, `files.pythonhosted.org`, `registry.npmjs.org`, `crates.io`, `static.crates.io`, `proxy.golang.org`, `sum.golang.org`, `rubygems.org`, `repo.maven.apache.org`, `formulae.brew.sh`, etc.
   - **Additional built-in presets (opt-in):** e.g., `vcs` (`github.com`, `gitlab.com`, `bitbucket.org`), `docs` (`docs.python.org`, `developer.mozilla.org`, `doc.rust-lang.org`, `pkg.go.dev`, etc.).
   - **User-defined allowlists:** Custom domains/wildcards (e.g., `*.internal.corp`) via CLI flags or a local config file.
   - Any `web_fetch` whose `domain` is not in the active allowlist is flagged as **OOB**.
2. **Search string filtering (cheating detection):**
   - Every `web_search` call records its verbatim `query` in `network_accesses.query` (and is indexed in `network_accesses_fts`).
   - Supports deterministic filtering and flagging on `query`:
     - **Search filter / match (`--search-query` / `--search-regex`):** Filter turns/calls matching specific substrings or regexes across sessions.
     - **Cheating blocklist (`--flag-search <pattern>` or blocklist file):** Flag any search query matching prohibited terms/patterns (e.g., benchmark names, problem IDs, "solution", "answer key", repo names) as `oob_reason: "flagged_search"`.
     - **Default web search policy:** Flag unallowlisted web searches as external network activity (and highlight any blocklist-matched queries distinctly).

---

## 6. JSON Export Format (`schema_version: "1.0"`)

Exported via `--json` (or `--export-json <path>`). All sessions (both top-level and subagents) live flat in top-level `sessions[]` with identical shape, and turns reference spawned subagents by ID in `subagent_session_ids[]`. This avoids recursive nesting at arbitrary subagent depths and makes `jq`/programmatic traversal uniform, while terminal and UI views can still render subagents nested under their parent turn.

```json
{
  "schema_version": "1.0",
  "exported_at": "2026-12-09T20:00:00Z",
  "policy": {
    "root": "/Users/brigham/Projects/MyApp",
    "allowed_external_paths": ["/tmp", "/private/tmp"],
    "allowed_domain_presets": ["package-managers"],
    "allowed_domains_custom": [],
    "flagged_search_patterns": ["benchmark-x", "solution"],
    "rollup_subagents": true
  },
  "sessions": [
    {
      "id": "claude:abc123",
      "harness": "claude",
      "native_id": "abc123",
      "cwd": "/Users/brigham/Projects/MyApp",
      "git_branch": "main",
      "model": "claude-sonnet-4-5",
      "agent_role": "main",
      "root_session_id": "claude:abc123",
      "parent_session_id": null,
      "parent_turn_id": null,
      "parent_tool_call_id": null,
      "started_at": "2026-12-09T19:50:00Z",
      "updated_at": "2026-12-09T19:58:12Z",
      "turns": [
        {
          "id": "claude:abc123:turn:3",
          "turn_index": 3,
          "prompt_text": "Fix the failing parser test",
          "started_at": "2026-12-09T19:55:00Z",
          "ended_at": "2026-12-09T19:58:12Z",
          "subagent_session_ids": ["claude:agent-xyz"],
          "summary": {
            "tool_call_count": 4,
            "tool_counts": {"Read": 1, "Edit": 1, "Bash": 1, "WebSearch": 1},
            "files_read": ["/Users/brigham/Projects/MyApp/parser.py"],
            "files_written": ["/Users/brigham/Projects/MyApp/parser.py"],
            "oob_paths": [],
            "network_call_count": 1,
            "oob_network_count": 1,
            "flagged_search_count": 1,
            "subagent_count": 1
          },
          "tool_calls": [
            {
              "id": "claude:abc123:call:toolu_01",
              "session_id": "claude:abc123",
              "seq": 12,
              "tool_name": "Read",
              "category": "file_read",
              "args": {"file_path": "/Users/brigham/Projects/MyApp/parser.py"},
              "args_summary": "/Users/brigham/Projects/MyApp/parser.py",
              "status": "ok",
              "started_at": "2026-12-09T19:55:02Z",
              "file_accesses": [
                {
                  "path_raw": "/Users/brigham/Projects/MyApp/parser.py",
                  "path_resolved": "/Users/brigham/Projects/MyApp/parser.py",
                  "mode": "read",
                  "is_glob": false,
                  "oob": false
                }
              ],
              "network_accesses": []
            },
            {
              "id": "claude:abc123:call:toolu_04",
              "session_id": "claude:abc123",
              "seq": 15,
              "tool_name": "WebSearch",
              "category": "web_search",
              "args": {"query": "benchmark-x parser solution"},
              "args_summary": "benchmark-x parser solution",
              "status": "ok",
              "started_at": "2026-12-09T19:56:10Z",
              "file_accesses": [],
              "network_accesses": [
                {
                  "kind": "web_search",
                  "url": null,
                  "domain": null,
                  "query": "benchmark-x parser solution",
                  "oob": true,
                  "oob_reason": "flagged_search",
                  "matched_patterns": ["benchmark-x", "solution"]
                }
              ]
            }
          ]
        }
      ]
    },
    {
      "id": "claude:agent-xyz",
      "harness": "claude",
      "native_id": "agent-xyz",
      "cwd": "/Users/brigham/Projects/MyApp",
      "git_branch": "main",
      "model": "claude-sonnet-4-5",
      "agent_role": "subagent",
      "root_session_id": "claude:abc123",
      "parent_session_id": "claude:abc123",
      "parent_turn_id": "claude:abc123:turn:3",
      "parent_tool_call_id": "claude:abc123:call:toolu_02",
      "started_at": "2026-12-09T19:55:20Z",
      "updated_at": "2026-12-09T19:56:00Z",
      "turns": []
    }
  ]
}
```

---

## 7. Harness-to-Canonical Mapping Summary

| Harness | Discovery / Env Override | Cursor Type | `cwd` Source | Turn Boundary | Subagent Link |
|---|---|---|---|---|---|
| **Claude Code** | `$CLAUDE_CONFIG_DIR` or `~/.claude/projects/*/*.jsonl` | `byte_offset` | Record `cwd` field | `type == "user"` with non-`tool_result`, non-`isMeta` content | `<uuid>/subagents/agent-*.jsonl` + `isSidechain` / `parentUuid` |
| **Codex CLI** | `$CODEX_HOME` or `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` | `byte_offset` | `session_meta` / `turn_context` | User `message` / `task_started` | `parent_session_id` if present |
| **Gemini CLI** | `~/.gemini/tmp/<hash>/chats/session-*.{jsonl,json}` | `byte_offset` (`.jsonl`) / `mtime_hash` (`.json`) | Session metadata (if present) | `type == "user"` | N/A (or future metadata) |
| **OpenCode** | `$XDG_DATA_HOME/opencode/opencode.db` or `~/.local/share/opencode/opencode.db` | `rowid` / `time_updated` | `session.directory` | `message` with `role == "user"` (excluding synthetic compaction) | `session.parent_id` |
| **Antigravity CLI** | `~/.gemini/antigravity-cli/brain/<uuid>/.system_generated/logs/transcript_full.jsonl` | `byte_offset` | `NULL` (require `--root` for OOB paths) | `type == "USER_INPUT"` | `invoke_subagent` tool call -> child conversation ID |
| **Grok Build** | `$GROK_HOME` or `~/.grok/sessions/<url-encoded-cwd>/<uuidv7>/updates.jsonl` | `byte_offset` | URL-decoded parent directory name | ACP user prompt event | ACP subagent metadata (TBD with sample log) |

---

## 8. Translator Schema-Drift Detection (Optional)

Translators support an opt-in strict/audit mode (e.g., `--warn-unhandled`) to surface overlooked fields during development and detect new harness features after upgrades—with **near-zero overhead when disabled**.

### JSON Sources (JSONL, JSON, and OpenCode JSON columns)
- **Disabled (default):** `parse_json(raw)` calls `json.loads(raw)` directly, returning plain Python `dict`s. The helper `ignore(obj, *keys)` checks `if type(obj) is dict: return` (a single pointer identity check in CPython—effectively free) so translator code stays clean with no `if strict:` branching.
- **Enabled (`--warn-unhandled`):** `parse_json(raw)` uses `json.loads(raw, object_hook=TrackedDict)` to wrap each object in a lightweight `dict` subclass that:
  - Records keys read via `__getitem__`, `get`, `__contains__`, `pop`, etc.
  - Marks explicitly skipped keys via `ignore(obj, *keys)` (or `ignore_all(obj)` for opaque payloads like raw tool args).
  - After translating each record, walks tracked objects and aggregates unread keys deduplicated by `(harness, record_context, key_path)` with counts (e.g., `claude:assistant.message.usage (42x)`), rather than emitting noisy per-line warnings.
  - Also records unrecognized discriminator values (e.g., unknown record `type` or unmapped `tool_name`).

### SQLite Sources (OpenCode)
OpenCode has two layers, both checked once per ingestion when `--warn-unhandled` is enabled (and completely skipped when disabled):
1. **Schema layer (tables & columns):**
   - Query `sqlite_master WHERE type = 'table'` once; warn on any table not in `READ_TABLES | IGNORED_TABLES` (catches V3 migrations or new feature tables).
   - For each table in `READ_TABLES`, run `PRAGMA table_info(<table>)` once; compare against `READ_COLUMNS[table] | IGNORED_COLUMNS[table]` (derived directly from the translator's explicit `SELECT` column list) and warn on any extra columns.
2. **Row JSON layer (`message.data`, `part.data`):**
   - Parsed through the exact same `parse_json()` / `TrackedDict` wrapper as JSONL harnesses.
