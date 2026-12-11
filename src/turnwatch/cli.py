"""CLI entrypoint for turnwatch."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
import sys

from turnwatch.audit import audit_session
from turnwatch.policy import (
    DEFAULT_DOMAIN_PRESETS,
    DEFAULT_EXTERNAL_PATHS,
    AuditPolicy,
    MissingRootError,
    load_config,
)
from turnwatch.report import export_json, render_terminal
from turnwatch.store import CanonicalStore
from turnwatch.translators import available_harnesses, discover_candidates, get_translator
from turnwatch.translators.tracking import SchemaTracker

_SUBCOMMANDS = {"audit", "sessions", "ingest", "search", "serve"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="turnwatch",
        description="Deterministic, zero-AI, read-only multi-harness AI agent turn auditor.",
    )
    sub = parser.add_subparsers(dest="command")

    # --- audit (default) ---
    p_audit = sub.add_parser("audit", help="Audit the most recent (or selected) session")
    _add_discovery_args(p_audit)
    _add_policy_args(p_audit)
    p_audit.add_argument("--db", type=Path, default=None, help="SQLite DB file (default: :memory:)")
    p_audit.add_argument("--session", dest="session_id", default=None, help="Audit a specific session ID")
    p_audit.add_argument("--last", action="store_true", help="Inspect only the most recent human turn")
    p_audit.add_argument("--turn", type=int, default=None, help="Inspect a specific 1-based human turn")
    p_audit.add_argument("--json", action="store_true", dest="as_json", help="Emit canonical JSON to stdout")
    p_audit.add_argument("--export-json", type=Path, default=None, help="Write canonical JSON to file")
    p_audit.add_argument(
        "--include-outputs",
        action="store_true",
        help="Include bounded tool output bodies in SQLite/JSON (off by default)",
    )
    p_audit.add_argument(
        "--include-thinking",
        action="store_true",
        help="Include agent thinking/reasoning blocks in SQLite/JSON (off by default)",
    )
    p_audit.add_argument(
        "--warn-unhandled",
        action="store_true",
        help="Enable schema-drift tracking and print unread-field warnings to stderr",
    )

    # --- sessions ---
    p_sessions = sub.add_parser("sessions", help="List discovered sessions sorted by mtime")
    _add_discovery_args(p_sessions)
    p_sessions.add_argument("--limit", type=int, default=20, help="Max sessions to display")
    p_sessions.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON list")

    # --- ingest ---
    p_ingest = sub.add_parser("ingest", help="Ingest discovered logs into a persistent SQLite DB")
    _add_discovery_args(p_ingest)
    p_ingest.add_argument("--db", type=Path, required=True, help="Target SQLite DB file")
    p_ingest.add_argument("--all", action="store_true", dest="ingest_all", help="Ingest all discovered sessions")
    p_ingest.add_argument("--limit", type=int, default=1, help="Number of recent sessions to ingest (ignored with --all)")
    p_ingest.add_argument("--include-outputs", action="store_true", help="Store bounded tool output bodies")
    p_ingest.add_argument("--include-thinking", action="store_true", help="Store agent thinking/reasoning blocks")
    p_ingest.add_argument("--warn-unhandled", action="store_true", help="Print schema-drift warnings to stderr")

    # --- search ---
    p_search = sub.add_parser("search", help="Search ingested network queries or tool calls via FTS5")
    p_search.add_argument("--db", type=Path, required=True, help="Canonical SQLite DB file")
    p_search.add_argument("--query", required=True, help="FTS5 query string")
    p_search.add_argument(
        "--target",
        choices=("network", "tools", "messages", "thinking"),
        default="network",
        help="Search network queries/URLs (default), tool calls, assistant messages, or thinking blocks",
    )
    p_search.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON results")

    # --- serve ---
    p_serve = sub.add_parser("serve", help="Run the local real-time web visualizer")
    _add_discovery_args(p_serve)
    _add_policy_args(p_serve)
    p_serve.add_argument("--db", type=Path, default=None, help="SQLite DB file (default: :memory:)")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=61484, help="Port to listen on (default: 61484)")
    p_serve.add_argument("--poll", type=float, default=0.5, help="File poll interval in seconds (default: 0.5)")
    p_serve.add_argument("--include-outputs", action="store_true", help="Enable tool output bodies by default in UI")
    p_serve.add_argument("--include-thinking", action="store_true", help="Enable thinking/reasoning blocks by default in UI")
    p_serve.add_argument("--open", action="store_true", dest="open_browser", help="Open browser on start")

    return parser


def _add_discovery_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--harness",
        choices=available_harnesses(),
        default=None,
        help="Restrict discovery to one harness",
    )
    p.add_argument(
        "--dir",
        dest="dirs",
        action="append",
        type=Path,
        default=[],
        help="Custom log directory or file (repeatable)",
    )


def _add_policy_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--root", default=None, help="Workspace root for OOB path checks")
    p.add_argument("--no-oob-paths", action="store_true", help="Skip OOB path checks")
    p.add_argument("--allow-path", action="append", default=[], help="Allowed external path (repeatable)")
    p.add_argument("--allow-preset", action="append", default=[], help="Network domain preset (repeatable)")
    p.add_argument("--allow-domain", action="append", default=[], help="Allowed domain/wildcard (repeatable)")
    p.add_argument(
        "--flag-search",
        action="append",
        default=[],
        help="Regex/substring pattern to flag web searches for cheating detection (repeatable)",
    )
    p.add_argument(
        "--search-blocklist",
        type=Path,
        default=None,
        help="File with newline-delimited search cheating patterns",
    )
    p.add_argument("--no-rollup", action="store_true", help="Do not roll up spawned subagents")
    p.add_argument("--config", type=Path, default=None, help="Path to TOML policy config")


def _normalize_argv(argv: Sequence[str]) -> list[str]:
    """Allow `turnwatch --last` without explicitly typing `audit`."""
    args = list(argv)
    if not args:
        return ["audit"]
    if args[0] in _SUBCOMMANDS or args[0] in ("-h", "--help"):
        return args
    return ["audit", *args]


def _build_policy(ns: argparse.Namespace) -> AuditPolicy:
    cfg = load_config(ns.config)

    ext_paths: list[str] = []
    if not cfg.replace_default_external_paths:
        ext_paths.extend(DEFAULT_EXTERNAL_PATHS)
    ext_paths.extend(cfg.allowed_external_paths)
    ext_paths.extend(ns.allow_path)

    presets: list[str] = []
    if not cfg.replace_default_domain_presets:
        presets.extend(DEFAULT_DOMAIN_PRESETS)
    presets.extend(cfg.allowed_domain_presets)
    presets.extend(ns.allow_preset)

    domains = [*cfg.allowed_domains, *ns.allow_domain]
    flag_patterns = [*cfg.flagged_search_patterns, *ns.flag_search]
    if ns.search_blocklist is not None:
        if not ns.search_blocklist.is_file():
            raise FileNotFoundError(f"Search blocklist file not found: {ns.search_blocklist}")
        for line in ns.search_blocklist.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                flag_patterns.append(stripped)

    return AuditPolicy(
        root=ns.root,
        check_oob_paths=not ns.no_oob_paths,
        allowed_external_paths=tuple(dict.fromkeys(ext_paths)),
        allowed_domain_presets=tuple(dict.fromkeys(presets)),
        allowed_domains=tuple(dict.fromkeys(domains)),
        named_domain_lists={k: tuple(v) for k, v in cfg.named_domain_lists.items()},
        flagged_search_patterns=tuple(dict.fromkeys(flag_patterns)),
        rollup_subagents=not ns.no_rollup,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    ns = parser.parse_args(_normalize_argv(sys.argv[1:] if argv is None else argv))

    try:
        if ns.command == "sessions":
            return _cmd_sessions(ns)
        if ns.command == "ingest":
            return _cmd_ingest(ns)
        if ns.command == "search":
            return _cmd_search(ns)
        if ns.command == "serve":
            return _cmd_serve(ns)
        return _cmd_audit(ns)
    except (MissingRootError, FileNotFoundError, KeyError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _cmd_sessions(ns: argparse.Namespace) -> int:
    candidates = discover_candidates(harness=ns.harness, custom_dirs=ns.dirs)[: ns.limit]
    if ns.as_json:
        payload = [
            {
                "harness": c.harness,
                "native_id": c.native_id,
                "session_id": f"{c.harness}:{c.native_id}" if c.native_id else None,
                "uri": c.uri,
                "file_size": c.file_size,
                "mtime_ns": c.mtime_ns,
                "subagent_files": len(c.related_uris),
            }
            for c in candidates
        ]
        print(json.dumps(payload, indent=2))
        return 0

    if not candidates:
        print("No sessions discovered.")
        return 0

    for c in candidates:
        sub_note = f" (+{len(c.related_uris)} subagents)" if c.related_uris else ""
        print(f"{c.harness}:{c.native_id}  {c.uri}{sub_note}")
    return 0


def _cmd_ingest(ns: argparse.Namespace) -> int:
    candidates = discover_candidates(harness=ns.harness, custom_dirs=ns.dirs)
    if not ns.ingest_all:
        candidates = candidates[: ns.limit]

    warnings: list[str] = []
    ingested_sessions: list[str] = []
    with CanonicalStore(ns.db) as store:
        for cand in candidates:
            tr = get_translator(cand.harness)
            tracker = SchemaTracker(cand.harness) if ns.warn_unhandled else None
            ingested_sessions.extend(
                tr.ingest(
                    cand,
                    store,
                    tracker=tracker,
                    include_outputs=ns.include_outputs,
                    include_thinking=ns.include_thinking,
                )
            )
            if tracker is not None:
                warnings.extend(tracker.format_warnings())

    for w in warnings:
        print(w, file=sys.stderr)
    print(f"Ingested {len(ingested_sessions)} session(s) into {ns.db}")
    return 0


def _cmd_search(ns: argparse.Namespace) -> int:
    if not ns.db.is_file():
        raise FileNotFoundError(f"Database file not found: {ns.db}")
    with CanonicalStore(ns.db) as store:
        if ns.target == "network":
            rows = store.search_network_queries(ns.query)
            if ns.as_json:
                print(
                    json.dumps(
                        [
                            {
                                "id": r.id,
                                "session_id": r.session_id,
                                "turn_id": r.turn_id,
                                "kind": r.kind,
                                "domain": r.domain,
                                "url": r.url,
                                "query": r.query,
                            }
                            for r in rows
                        ],
                        indent=2,
                    )
                )
            else:
                for r in rows:
                    target = r.url or r.query or ""
                    print(f"[{r.session_id}] {r.kind}: {target}")
        elif ns.target == "tools":
            rows = store.search_tool_calls(ns.query)
            if ns.as_json:
                print(
                    json.dumps(
                        [
                            {
                                "id": r.id,
                                "session_id": r.session_id,
                                "turn_id": r.turn_id,
                                "seq": r.seq,
                                "tool_name": r.tool_name,
                                "category": r.category,
                                "args_summary": r.args_summary,
                            }
                            for r in rows
                        ],
                        indent=2,
                    )
                )
            else:
                for r in rows:
                    print(f"[{r.session_id}] #{r.seq} {r.tool_name}: {r.args_summary}")
        else:
            kind_filter = "thinking" if ns.target == "thinking" else None
            rows = store.search_assistant_messages(ns.query, kind=kind_filter)
            if ns.as_json:
                print(
                    json.dumps(
                        [
                            {
                                "id": r.id,
                                "session_id": r.session_id,
                                "turn_id": r.turn_id,
                                "seq": r.seq,
                                "kind": r.kind,
                                "phase": r.phase,
                                "text": r.text,
                                "created_at": r.created_at,
                            }
                            for r in rows
                        ],
                        indent=2,
                    )
                )
            else:
                for r in rows:
                    preview = " ".join(r.text.split())[:140]
                    print(f"[{r.session_id}] #{r.seq} ({r.kind}): {preview}")
    return 0


def _cmd_audit(ns: argparse.Namespace) -> int:
    policy = _build_policy(ns)
    db_path: str | Path = ns.db if ns.db is not None else ":memory:"
    warnings: list[str] = []

    with CanonicalStore(db_path, enable_fts=ns.db is not None, check_same_thread=False) as store:
        target_session_id: str | None = ns.session_id

        # If auditing from a file DB and --session already exists with no --dir, skip discovery
        if target_session_id and ns.db is not None and store.get_session(target_session_id) and not ns.dirs:
            pass
        else:
            candidates = discover_candidates(harness=ns.harness, custom_dirs=ns.dirs)
            if not candidates:
                raise FileNotFoundError("No harness session logs discovered.")

            chosen = None
            if target_session_id:
                for cand in candidates:
                    if f"{cand.harness}:{cand.native_id}" == target_session_id or cand.native_id == target_session_id:
                        chosen = cand
                        break
                    # Check if user asked for a specific subagent session ID
                    for sub_uri in cand.related_uris:
                        sub_stem = Path(sub_uri).stem
                        if f"{cand.harness}:{sub_stem}" == target_session_id or sub_stem == target_session_id:
                            chosen = cand
                            break
                    if chosen is not None:
                        break
                if chosen is None:
                    raise KeyError(f"Session not found in discovered logs: {target_session_id}")
            else:
                chosen = candidates[0]

            tr = get_translator(chosen.harness)
            tracker = SchemaTracker(chosen.harness) if ns.warn_unhandled else None
            affected = tr.ingest(
                chosen,
                store,
                tracker=tracker,
                include_outputs=ns.include_outputs,
                include_thinking=ns.include_thinking,
            )
            if tracker is not None:
                warnings.extend(tracker.format_warnings())

            if target_session_id is None:
                if not affected:
                    raise KeyError(f"No session records parsed from {chosen.uri}")
                target_session_id = affected[0]
            elif ":" not in target_session_id:
                target_session_id = f"{chosen.harness}:{target_session_id}"

        report = audit_session(
            store,
            target_session_id,
            policy,
            last_only=ns.last,
            turn_index=ns.turn,
            schema_warnings=warnings,
        )

    for w in warnings:
        print(w, file=sys.stderr)

    if ns.export_json is not None:
        ns.export_json.parent.mkdir(parents=True, exist_ok=True)
        ns.export_json.write_text(json.dumps(export_json(report), indent=2) + "\n", encoding="utf-8")

    if ns.as_json:
        print(json.dumps(export_json(report), indent=2))
    else:
        print(render_terminal(report))
    return 0


def _cmd_serve(ns: argparse.Namespace) -> int:
    import webbrowser
    from turnwatch.server import VisualizerState, create_server

    policy = _build_policy(ns)
    db_path: str | Path = ns.db if ns.db is not None else ":memory:"

    with CanonicalStore(db_path, enable_fts=ns.db is not None, check_same_thread=False) as store:
        state = VisualizerState(
            store=store,
            base_policy=policy,
            harness=ns.harness,
            custom_dirs=ns.dirs,
            poll_interval=max(0.1, ns.poll),
            include_outputs=ns.include_outputs,
            include_thinking=ns.include_thinking,
        )
        server = create_server(state, host=ns.host, port=ns.port)
        url = f"http://{ns.host}:{server.server_port}/"
        state.start_watcher()
        print(f"turnwatch visualizer listening on {url} (Ctrl+C to stop)")
        if ns.open_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            state.stop()
            server.server_close()
    return 0
