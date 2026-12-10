# AgentAnalyzer

A 100% deterministic, zero-AI, read-only local CLI tool to audit AI coding agent turns across multiple harnesses.

Translates harness-specific logs into a canonical SQLite store (WAL + FTS5, `:memory:` or file-backed) and a flat `schema_version: "1.0"` JSON export format.

## Supported Harnesses

| Harness | Default Log Location | Env Override | Status |
|---|---|---|---|
| **Claude Code** | `~/.claude/projects/<encoded>/<uuid>.jsonl` (+ `subagents/`) | `CLAUDE_CONFIG_DIR` | Supported |
| **Codex CLI** | `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` | `CODEX_HOME` | Supported |
| **OpenCode** | `~/.local/share/opencode/opencode.db` (read-only WAL SQLite) | `XDG_DATA_HOME` | Supported |
| **Antigravity CLI** | `~/.gemini/antigravity-cli/brain/<uuid>/.system_generated/logs/transcript_full.jsonl` | `ANTIGRAVITY_CLI_HOME` | Supported |
| **Gemini CLI** | `~/.gemini/tmp/<hash>/chats/session-*.{jsonl,json}` | `GEMINI_CLI_HOME` | Supported |
| **Grok Build** | `~/.grok/sessions/<url-encoded-cwd>/<uuidv7>/updates.jsonl` | `GROK_HOME` | TODO |

## Install

Requires Python `>=3.11` (zero external runtime dependencies):

```bash
pip install -e .
```

Or run directly without installing:

```bash
PYTHONPATH=src python3 -m agent_analyzer --help
```

## Quick Start

```bash
# Audit the most recent turn of the most recently modified session across all harnesses
agent-analyzer --last

# Audit a specific harness
agent-analyzer --harness codex --last
agent-analyzer --harness opencode --last
agent-analyzer --harness antigravity --root /path/to/repo --last

# Emit canonical JSON (flat top-level sessions[] + subagent_session_ids)
agent-analyzer --last --json

# Flag web searches matching cheating/benchmark patterns + add built-in domain presets
agent-analyzer --last --allow-preset vcs --allow-preset docs --flag-search "benchmark-x" --flag-search "answer key"

# Isolate main session without rolling up spawned subagents
agent-analyzer --last --no-rollup

# List recently discovered sessions across harnesses
agent-analyzer sessions --limit 10

# Persist to a WAL SQLite DB (fast incremental updates) and search via FTS5
agent-analyzer ingest --db ./audit.db --all
agent-analyzer search --db ./audit.db --query "benchmark"

# Detect schema drift / new harness fields (near-zero overhead when omitted)
agent-analyzer --last --warn-unhandled

# Launch the real-time web visualizer (http://127.0.0.1:61484/)
agent-analyzer serve --open
```

## Policy Configuration (`~/.config/agent-analyzer/config.toml`)

Optional TOML config file (or pass `--config <path>`):

```toml
[paths]
allowed_external = ["/opt/shared-fixtures"]
replace_defaults = false  # keeps /tmp by default

[network]
presets = ["vcs", "docs"]  # added to default "package-managers" preset
allowed_domains = ["*.internal.corp"]

[network.lists]
my-team = ["docs.internal.corp", "registry.internal.corp"]

[search]
flag_patterns = ["benchmark-x", "answer\\s+key"]
```

## Development & Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

See [SPEC.md](SPEC.md), [FORMAT.md](FORMAT.md), and [DESIGN.md](DESIGN.md) for architecture and schema details.
