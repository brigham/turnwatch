# AgentAnalyzer Real-Time Visualizer

A standalone, zero-build, local web inspector served by `agent-analyzer serve` on `127.0.0.1:61484` (allocated via `/Users/brigham/Projects/PortRegistry/`).

## Design Principles
- **Restrained developer tool:** Neutral light/dark palettes via `prefers-color-scheme`, system sans-serif UI typography, monospace strictly for paths, commands, URLs, and raw JSON.
- **No decorative furniture:** Flat solid surfaces separated by 1px hairline rules and whitespace—no nested card grids, no gradients, no emojis, no uppercase monospace eyebrows, no pulsing "LIVE" dots.
- **Color reserved for state:** Muted neutrals for normal in-bounds activity; semantic red for OOB paths, flagged cheating searches, and errored tool calls; semantic amber for unallowlisted external domains and in-progress (`pending`) calls.
- **Asymmetric layout:** Collapsible left session rail (~240px), thin single-line control bar, large primary turn/tool-call canvas, and an on-demand right-side detail inspector when a tool call is selected.

## Endpoints
- `GET /` (`index.html`, `styles.css`, `app.js`) — static zero-build frontend bundled in `src/agent_analyzer/web/`.
- `GET /api/presets` — built-in domain presets and initial policy defaults from CLI / TOML config.
- `GET /api/sessions` — discovered sessions across harnesses sorted by `mtime_ns`.
- `GET /api/audit` — canonical `schema_version: "1.0"` JSON from `export_json(audit_session(...))` (returns HTTP 422 `{error: "missing_root"}` if OOB path checks require `--root`).
- `GET /api/events` — Server-Sent Events (SSE) stream driven by incremental `mtime_ns`/`file_size` polling (~500ms) and WAL SQLite cursor upserts.
