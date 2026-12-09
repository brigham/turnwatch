# Multi-Harness Deterministic Turn Auditor

## Goal
Build a 100% deterministic, zero-AI, read-only local tool to audit AI coding agent turns for fast manual review.
Convert each log to a common structure we design first. This allows all subsequent steps to work for new agent harnesses by creating a 
translator to our common structure.
It is not necessary to use JSONL as the common format. Consider using a more efficient format, since we will likely want to search, filter,
and aggregate these.

## Core Requirements
- **Zero AI / Zero network calls:** Strictly local, deterministic parsing.
- **Read-only:** Never block or modify harness sessions or configs.
- **Per-turn breakdown:** Group tool calls and file edits by human turn (with `--last` to inspect only the most recent turn).
- **Auto-discovery:** Find the most recently modified session across installed harnesses, respecting env overrides (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `XDG_DATA_HOME`, `GROK_HOME`).
- **User control:** Users can still provide a custom directory (or multiple).

## Analysis
We need to support:
- **Tool call breakdown:** Which tools were used and with what arguments
- **Paths used:** And whether they were reads or writes, and flagging out-of-bounds paths
- **External network calls:** Searches and direct URL lookups, and flagging out-of-bounds URLs or searches

## Language
Python. If we end up deciding performance is poor, I'd consider Rust before golang.

## Canonical Format
SQLite with FTS and WAL concurrency.

The command will support emitting to a file or using a :memory: database for immediate operations (need to perf test on long sessions).

Also, define a JSON format that we can export for other tools that don't want to integrate with SQLite.

## Tool Calls
KISS at first. For the MVP, don't need to try and interpret shell calls.

## OOB path rules
Identify the root if possible. If OOB path features are requested, but root is not available, require --root. Have a default set of allowed "external" paths, but make it customizable.

## OOB Network rules
Create a default allow list of common package managers. Have a facility to create additional allowlists (documentation pages, source control sites, etc) that can be specified. Some can be built-in, but also user can specify.

## Subagents
Keep them separately auditable, but also allow rolling them up as part of the agent that spawned them (default behavior), including --last.

## Harness Log Formats & Gotchas
Initial understanding here, but you may need to go deeper.

1. **Claude Code**
   - Path: `~/.claude/projects/<encoded-path>/<uuid>.jsonl`
   - Shape: Append-only JSONL linked by `uuid`/`parentUuid`. Tool calls are `tool_use` blocks inside `type: "assistant"` (`message.content[]`); results are `tool_result` blocks inside `type: "user"` (do not count `tool_result`-only user records as new human turns).
   - Gotcha: Subagents write to `<uuid>/subagents/agent-*.jsonl`.

2. **Codex CLI**
   - Path: `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`
   - Shape: `response_item` records with `payload.type` in (`function_call`, `custom_tool_call`, `local_shell_call`).
   - Gotcha: `payload.arguments` is often a JSON-encoded string needing a second parse. Edits frequently use `apply_patch` where file paths are inside the patch body (`*** Update File: <path>`).

3. **Gemini CLI**
   - Path: `~/.gemini/tmp/<project-hash>/chats/session-*.{jsonl,json}`
   - Shape: `user`, `gemini` (contains `toolCalls[]` with `name` and `args`), and `message_update` records.
   - Gotcha: `message_update` records patch earlier messages by `id`.

4. **OpenCode**
   - Path: `~/.local/share/opencode/opencode.db` (SQLite, WAL mode)
   - Shape: V1 tables (`session`, `message`, `part`) and V2 tables (`session_v2`, `session_message`, `session_part`) can coexist. Tool calls live in `part.data` (`type: "tool"`, with `state.input` and `state.output`).
   - Gotcha: Always open read-only (`?mode=ro`). Filter out synthetic `role: "user"` compaction messages.

5. **Antigravity CLI**
   - Path: `~/.gemini/antigravity-cli/brain/<uuid>/.system_generated/logs/transcript_full.jsonl` (prefer over `transcript.jsonl` to avoid silent truncation).
   - Shape: `USER_INPUT`, `PLANNER_RESPONSE` (`tool_calls[]`), and separate tool-result records (`RUN_COMMAND`, `VIEW_FILE`, `CODE_ACTION`, etc.) paired positionally.
   - Gotcha: No `cwd` is recorded in the transcript.

6. **Grok Build**
   - Path: `~/.grok/sessions/<url-encoded-cwd>/<uuidv7>/updates.jsonl`
   - Shape: Append-only JSONL of ACP (Agent Client Protocol) session update events.

## Real-time support
Track per-source cursors/watermarks (byte offset, `rowid`, `mtime`) and idempotent upserts so the future real-time visualizer can plug straight into the same ingestion layer

## Future Looking
In the future, we will want to build a visualizer that can run in "real-time" with an active agent session. Consider that in your design.
