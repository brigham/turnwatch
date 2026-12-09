# AgentAnalyzer Architecture & API Design

This document defines the package layout, internal module contracts, CLI surface, and vertical-slice build plan for **AgentAnalyzer** (see [SPEC.md](SPEC.md) for requirements and [FORMAT.md](FORMAT.md) for the canonical SQLite/JSON schemas).

---

## 1. Filesystem & Package Layout

Zero external runtime dependencies; requires Python `>=3.11` (uses stdlib `sqlite3`, `tomllib`, `argparse`, `json`, `urllib.parse`, `re`, `pathlib`, `dataclasses`).

```text
AgentAnalyzer/
├── SPEC.md
├── FORMAT.md
├── DESIGN.md
├── pyproject.toml                   # package metadata + console_script `agent-analyzer`
├── src/
│   └── agent_analyzer/
│       ├── __init__.py
│       ├── __main__.py              # `python -m agent_analyzer`
│       ├── models.py                # canonical dataclasses (Source, Session, Turn, ToolCall, FileAccess, NetworkAccess, Cursor)
│       ├── store/
│       │   ├── __init__.py
│       │   ├── schema.py            # SQLite DDL, indexes, FTS5 virtual tables & triggers
│       │   └── db.py                # CanonicalStore (:memory: or WAL file DB, idempotent upserts, queries, FTS)
│       ├── translators/
│       │   ├── __init__.py          # Registry of available harnesses + auto-discovery coordinator
│       │   ├── base.py              # HarnessTranslator Protocol + SourceCandidate
│       │   ├── tracking.py          # parse_json(), TrackedDict, ignore(), SchemaTracker, check_sqlite_schema()
│       │   ├── facts.py             # shared tool-category & file/network fact extraction helpers (incl. apply_patch)
│       │   ├── claude.py            # Claude Code translator
│       │   ├── codex.py             # Codex CLI translator
│       │   ├── opencode.py          # OpenCode SQLite translator
│       │   ├── antigravity.py       # Antigravity CLI translator
│       │   ├── gemini.py            # Gemini CLI translator
│       │   └── grok.py              # Grok Build (ACP) translator
│       ├── policy/
│       │   ├── __init__.py
│       │   ├── presets.py           # built-in domain allowlists (`package-managers`, `vcs`, `docs`) & default external paths
│       │   ├── config.py            # TOML config loader (~/.config/agent-analyzer/config.toml or --config)
│       │   └── evaluator.py         # deterministic OOB path, OOB domain, and search-string cheating evaluators
│       ├── audit.py                 # AuditEngine: session/turn query + subagent roll-up + policy evaluation -> AuditReport
│       ├── report/
│       │   ├── __init__.py
│       │   ├── terminal.py          # concise human-readable terminal renderer
│       │   └── json_export.py       # schema_version "1.0" flat-sessions JSON exporter
│       └── cli.py                   # argparse CLI entrypoint
└── tests/
    ├── fixtures/                    # small, anonymized real-shape logs per harness
    │   ├── claude/
    │   ├── codex/
    │   ├── opencode/
    │   ├── antigravity/
    │   ├── gemini/
    │   └── grok/
    ├── test_store.py
    ├── test_tracking.py
    ├── test_policy.py
    ├── test_audit.py
    ├── test_cli.py
    └── test_translators/
        ├── test_claude.py
        ├── test_codex.py
        ├── test_opencode.py
        ├── test_antigravity.py
        ├── test_gemini.py
        └── test_grok.py
```

---

## 2. Internal APIs & Module Contracts

### 2.1 `store.CanonicalStore`
Owns all SQLite access. Works identically for `:memory:` and file-backed WAL databases.

```python
class CanonicalStore:
    def __init__(self, path: str | Path = ":memory:", *, enable_fts: bool = True) -> None: ...
    def close(self) -> None: ...
    def transaction(self) -> ContextManager[None]: ...

    # Watermarks
    def get_source(self, harness: str, uri: str) -> SourceRecord | None: ...
    def upsert_source(self, source: SourceRecord) -> None: ...

    # Idempotent entity upserts (ON CONFLICT(id) DO UPDATE)
    def upsert_session(self, session: SessionRecord) -> None: ...
    def upsert_turn(self, turn: TurnRecord) -> None: ...
    def upsert_tool_call(self, call: ToolCallRecord) -> None: ...
    def upsert_file_access(self, access: FileAccessRecord) -> None: ...
    def upsert_network_access(self, access: NetworkAccessRecord) -> None: ...

    # Queries (used by audit.py, CLI, and future real-time UI)
    def list_sessions(self, *, harness: str | None = None, limit: int = 20) -> list[SessionRecord]: ...
    def get_session(self, session_id: str) -> SessionRecord | None: ...
    def get_turns(self, session_id: str, *, last_only: bool = False) -> list[TurnRecord]: ...
    def get_descendant_sessions(self, turn_id: str) -> list[SessionRecord]: ...
    def get_tool_calls(self, turn_ids: Sequence[str]) -> list[ToolCallRecord]: ...
    def get_file_accesses(self, turn_ids: Sequence[str]) -> list[FileAccessRecord]: ...
    def get_network_accesses(self, turn_ids: Sequence[str]) -> list[NetworkAccessRecord]: ...

    # Full-text search (FTS5)
    def search_network_queries(self, fts_query: str) -> list[NetworkAccessRecord]: ...
    def search_tool_calls(self, fts_query: str) -> list[ToolCallRecord]: ...
```

### 2.2 `translators.HarnessTranslator`
Every harness implements this single protocol. Both batch CLI runs and a future real-time file watcher call the exact same `discover` and `ingest` methods.

```python
@dataclass(slots=True)
class SourceCandidate:
    harness: str
    uri: str                   # canonical file path or sqlite URI
    native_id: str | None
    mtime_ns: int
    file_size: int
    related_uris: list[str] = field(default_factory=list)  # e.g., Claude subagents/

class HarnessTranslator(Protocol):
    name: str                  # 'claude' | 'codex' | 'opencode' | 'antigravity' | 'gemini' | 'grok'

    def discover(
        self,
        custom_dirs: Sequence[Path] = (),
        env: Mapping[str, str] = os.environ,
    ) -> list[SourceCandidate]:
        """Find candidate session sources, read-only, respecting env overrides."""
        ...

    def ingest(
        self,
        candidate: SourceCandidate,
        store: CanonicalStore,
        tracker: SchemaTracker | None = None,
    ) -> list[str]:
        """Incrementally ingest from saved cursor to EOF; returns affected session_ids."""
        ...
```

### 2.3 `translators.tracking` (Optional Schema-Drift Detection)
Zero overhead when `tracker is None`:

```python
def parse_json(raw: str, tracker: SchemaTracker | None, context: str = "") -> Any:
    if tracker is None:
        return json.loads(raw)
    return tracker.parse_json(raw, context=context)

def ignore(reason: str, obj: Any, *keys: str) -> None:
    if type(obj) is dict:   # CPython pointer-identity check; fast no-op when tracking is off
        return
    if isinstance(obj, TrackedDict):
        obj.ignore(*keys)

def ignore_all(reason: str, obj: Any) -> None:
    if type(obj) is dict:
        return
    if isinstance(obj, TrackedDict):
        obj.ignore_all()
```

For SQLite sources (OpenCode), `tracker.check_sqlite_schema(conn, read_tables, ignored_tables, read_columns, ignored_columns)` runs once per ingestion only when `tracker is not None`.

### 2.4 `policy` & `audit`
- `AuditPolicy` holds:
  - `root: Path | None` (CLI `--root`, else `session.cwd`; raises `MissingRootError` if path OOB checks are requested and root is `None`)
  - `allowed_external_paths: tuple[Path, ...]`
  - `allowed_domain_presets: tuple[str, ...]` (default: `("package-managers",)`)
  - `allowed_domains: tuple[str, ...]` (custom domains / wildcards like `*.docs.rs`)
  - `flagged_search_patterns: tuple[str, ...]` (regex or substring rules for cheating detection)
  - `rollup_subagents: bool` (default: `True`)
- `audit_session(store, session_id, policy, *, last_only=False) -> AuditReport` produces a pure data `AuditReport` (sessions, turns, rolled-up summaries, annotated tool calls, OOB paths, OOB network calls, flagged searches, schema-drift warnings).
- Both `report.terminal.render_terminal(report)` and `report.json_export.export_json(report)` consume `AuditReport` directly—no SQL or policy logic in reporters.

---

## 3. CLI Surface

Default invocation requires no subcommand for the common case (`agent-analyzer --last`). Subcommands handle secondary workflows cleanly:

```text
# Default: auto-discover most recently modified session across all harnesses and audit it
agent-analyzer [audit] [OPTIONS]

# List discovered sessions across harnesses (sorted by mtime)
agent-analyzer sessions [--harness NAME] [--dir PATH ...] [--limit N] [--json]

# Ingest logs into a persistent SQLite DB without printing an audit report
agent-analyzer ingest --db PATH [--harness NAME] [--dir PATH ...] [--all] [--warn-unhandled]

# Search across ingested sessions (FTS5 / regex on search queries or tool calls)
agent-analyzer search --db PATH [--query PATTERN] [--tool NAME] [--oob-only] [--json]
```

### Core `audit` Options
| Flag | Description |
|---|---|
| `--last` | Inspect only the most recent human turn (including rolled-up subagents) |
| `--turn N` | Inspect a specific 1-based human turn |
| `--session ID` | Audit a specific session ID (top-level or subagent) instead of auto-discovering latest |
| `--harness NAME` | Restrict auto-discovery to one harness (`claude`, `codex`, `opencode`, `antigravity`, `gemini`, `grok`) |
| `--dir PATH` | Custom log directory or file (repeatable; overrides or supplements default discovery) |
| `--db PATH` | Use a persistent SQLite file instead of `:memory:` |
| `--root PATH` | Workspace root for OOB path checks (required if harness omits `cwd` and OOB path checks are enabled) |
| `--no-oob-paths` | Skip OOB path evaluation (allows auditing Antigravity without `--root`) |
| `--allow-path PATH` | Add an allowed external path (repeatable) |
| `--allow-preset NAME` | Add a built-in network allowlist preset (`package-managers`, `vcs`, `docs`; repeatable) |
| `--allow-domain PATTERN` | Add a custom allowed domain or wildcard (repeatable) |
| `--flag-search PATTERN` | Flag web search queries matching this regex/substring for cheating detection (repeatable) |
| `--search-blocklist FILE` | Load newline-delimited search cheating patterns from file |
| `--no-rollup` | Audit only the selected session without rolling up spawned subagents |
| `--config FILE` | Load policy defaults from a TOML file (defaults to `~/.config/agent-analyzer/config.toml` if present) |
| `--json` / `--export-json FILE` | Emit canonical `schema_version: "1.0"` JSON to stdout or file |
| `--warn-unhandled` | Enable schema-drift tracking and print deduplicated unread-key / unknown-column warnings to stderr |

---

## 4. Real-Time Visualizer Extension Seam

When we build the live visualizer later, no core code needs to change:
1. A watcher loop periodically calls `translator.discover()` + `translator.ingest(candidate, store)` into a WAL-mode SQLite file.
2. Because `ingest()` seeks from `sources.cursor_value` and upserts atomically, each tick only processes newly appended bytes/rows.
3. The visualizer reads `CanonicalStore` concurrently (via WAL) and calls `audit_session()` / `export_json()` to render live turn updates (or serves them over a local HTTP/SSE endpoint).

---

## 5. Build Plan (Vertical Slices)

1. **Slice 1 — Foundation + Claude Code (end-to-end MVP):**
   - `pyproject.toml`, `models.py`, `store/` (SQLite + FTS5 + watermarks), `translators/tracking.py`, `translators/facts.py`, `policy/`, `audit.py`, `report/` (terminal + JSON), `cli.py`, and `translators/claude.py` (including subagent roll-up).
   - Verify end-to-end on real local Claude Code sessions with `--last`, `--json`, and `--warn-unhandled`.
2. **Slice 2 — Codex CLI & OpenCode:**
   - `translators/codex.py` (double-encoded JSON args + `apply_patch` parser).
   - `translators/opencode.py` (`?mode=ro` WAL-safe reader, V1/V2 tables, compaction filter, SQLite schema-drift check).
3. **Slice 3 — Antigravity CLI & Gemini CLI:**
   - `translators/antigravity.py` (`transcript_full.jsonl`, positional result pairing, `--root` guard).
   - `translators/gemini.py` (`.jsonl`/`.json` + `message_update` patching).
4. **Slice 4 — Grok Build & Performance Tuning:**
   - `translators/grok.py` (once sample ACP `updates.jsonl` logs are available).
   - Benchmark `:memory:` vs file-backed SQLite + FTS5 on large multi-thousand-tool-call sessions.
