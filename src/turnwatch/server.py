"""Local read-only HTTP + SSE server for the real-time turnwatch visualizer."""

from __future__ import annotations

from collections.abc import Sequence
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.resources as importlib_resources
import json
import os
from pathlib import Path
import queue
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

from turnwatch.audit import audit_session
from turnwatch.models import SourceCandidate
from turnwatch.policy import AuditPolicy, DOMAIN_PRESETS, MissingRootError
from turnwatch.report import export_json
from turnwatch.store import CanonicalStore
from turnwatch.translators import available_harnesses, discover_candidates, get_translator
from turnwatch.translators.antigravity import peek_session_title as peek_antigravity_title

DEFAULT_PORT = 61484
DEFAULT_HOST = "127.0.0.1"


class VisualizerState:
    """Thread-safe coordinator for CanonicalStore, discovery cache, and SSE subscribers."""

    def __init__(
        self,
        *,
        store: CanonicalStore,
        base_policy: AuditPolicy,
        harness: str | None = None,
        custom_dirs: Sequence[Path] = (),
        poll_interval: float = 0.5,
        include_outputs: bool = False,
        include_thinking: bool = False,
    ) -> None:
        self.store = store
        self.base_policy = base_policy
        self.harness = harness
        self.custom_dirs = tuple(custom_dirs)
        self.poll_interval = poll_interval
        self.default_include_outputs = include_outputs
        self.default_include_thinking = include_thinking

        self._lock = threading.RLock()
        self._candidates: list[SourceCandidate] = []
        self._candidates_by_sid: dict[str, SourceCandidate] = {}
        self._last_discovery: float = 0.0
        self._watched_mtimes: dict[str, tuple[int, int]] = {}
        self._label_cache: dict[tuple[str, int], str] = {}
        self._ingested_with_outputs: set[str] = set()
        self._ingested_with_thinking: set[str] = set()
        self._subscribers: set[queue.Queue[dict[str, Any]]] = set()
        self._sub_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._watcher_thread: threading.Thread | None = None

    def start_watcher(self) -> None:
        if self._watcher_thread is not None:
            return
        self._watcher_thread = threading.Thread(
            target=self._watch_loop,
            name="turnwatch-watcher",
            daemon=True,
        )
        self._watcher_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._watcher_thread is not None:
            self._watcher_thread.join(timeout=2.0)

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=32)
        with self._sub_lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._sub_lock:
            self._subscribers.discard(q)

    def _broadcast(self, event: dict[str, Any]) -> None:
        with self._sub_lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(event)
            except queue.Full:
                # Drop oldest event if a client is slow
                try:
                    q.get_nowait()
                    q.put_nowait(event)
                except queue.Empty:
                    pass

    def refresh_discovery(self, *, force: bool = False) -> list[SourceCandidate]:
        now = time.monotonic()
        with self._lock:
            if not force and self._candidates and (now - self._last_discovery) < 1.5:
                return list(self._candidates)
            cands = discover_candidates(harness=self.harness, custom_dirs=self.custom_dirs)
            self._candidates = cands
            self._candidates_by_sid = {
                f"{c.harness}:{c.native_id}": c for c in cands if c.native_id
            }
            self._last_discovery = now
            return list(cands)

    def list_sessions_payload(self, *, harness: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        cands = self.refresh_discovery()
        if harness:
            cands = [c for c in cands if c.harness == harness]
        out: list[dict[str, Any]] = []
        with self._lock:
            for c in cands[:limit]:
                sid = f"{c.harness}:{c.native_id}" if c.native_id else c.uri
                sess = self.store.get_session(sid)
                title = sess.title if sess else None
                if title is None and c.harness == "antigravity":
                    cache_key = (c.uri, c.mtime_ns)
                    if cache_key in self._label_cache:
                        title = self._label_cache[cache_key]
                    else:
                        peeked = peek_antigravity_title(c.uri)
                        if peeked:
                            self._label_cache[cache_key] = peeked
                            title = peeked
                label = _session_label(c, sess.cwd if sess else None, title)
                out.append(
                    {
                        "session_id": sid,
                        "harness": c.harness,
                        "native_id": c.native_id,
                        "label": label,
                        "cwd": sess.cwd if sess else None,
                        "title": title,
                        "mtime_ns": c.mtime_ns,
                        "file_size": c.file_size,
                        "subagent_files": len(c.related_uris),
                    }
                )
        return out

    def audit_payload(
        self,
        *,
        session_id: str | None,
        last_only: bool,
        rollup: bool,
        root_override: str | None,
        check_oob_paths: bool,
        presets: tuple[str, ...] | None,
        extra_domains: tuple[str, ...],
        flag_patterns: tuple[str, ...],
        include_outputs: bool | None = None,
        include_thinking: bool | None = None,
    ) -> dict[str, Any]:
        cands = self.refresh_discovery()
        want_outputs = (
            self.default_include_outputs if include_outputs is None else include_outputs
        )
        want_thinking = (
            self.default_include_thinking if include_thinking is None else include_thinking
        )
        with self._lock:
            chosen: SourceCandidate | None = None
            target_sid = session_id

            if target_sid:
                chosen = self._candidates_by_sid.get(target_sid)
                if chosen is None:
                    # Also check subagent URIs
                    for c in cands:
                        for sub_uri in c.related_uris:
                            if f"{c.harness}:{Path(sub_uri).stem}" == target_sid:
                                chosen = c
                                break
                        if chosen is not None:
                            break
            elif cands:
                chosen = cands[0]

            if chosen is not None:
                needs_reingest = (
                    (want_outputs and chosen.uri not in self._ingested_with_outputs)
                    or (want_thinking and chosen.uri not in self._ingested_with_thinking)
                )
                if needs_reingest:
                    # Re-ingest from start if outputs or thinking were previously skipped
                    self.store.reset_source_cursor(chosen.harness, chosen.uri)
                    for sub_uri in chosen.related_uris:
                        self.store.reset_source_cursor(chosen.harness, sub_uri)
                tr = get_translator(chosen.harness)
                eff_outputs = want_outputs or chosen.uri in self._ingested_with_outputs
                eff_thinking = want_thinking or chosen.uri in self._ingested_with_thinking
                affected = tr.ingest(
                    chosen,
                    self.store,
                    include_outputs=eff_outputs,
                    include_thinking=eff_thinking,
                )
                if eff_outputs:
                    self._ingested_with_outputs.add(chosen.uri)
                if eff_thinking:
                    self._ingested_with_thinking.add(chosen.uri)
                if target_sid is None:
                    if not affected:
                        raise KeyError(f"No session records parsed from {chosen.uri}")
                    target_sid = affected[0]
                self._watched_mtimes[chosen.uri] = (chosen.mtime_ns, chosen.file_size)

            if target_sid is None:
                raise FileNotFoundError("No harness session logs discovered.")

            policy = AuditPolicy(
                root=root_override if root_override else self.base_policy.root,
                check_oob_paths=check_oob_paths,
                allowed_external_paths=self.base_policy.allowed_external_paths,
                allowed_domain_presets=(
                    presets if presets is not None else self.base_policy.allowed_domain_presets
                ),
                allowed_domains=tuple(
                    dict.fromkeys([*self.base_policy.allowed_domains, *extra_domains])
                ),
                named_domain_lists=self.base_policy.named_domain_lists,
                flagged_search_patterns=tuple(
                    dict.fromkeys([*self.base_policy.flagged_search_patterns, *flag_patterns])
                ),
                rollup_subagents=rollup,
            )

            report = audit_session(
                self.store,
                target_sid,
                policy,
                last_only=last_only,
            )
            return export_json(report)

    def presets_payload(self) -> dict[str, Any]:
        return {
            "harnesses": list(available_harnesses()),
            "domain_presets": {k: list(v) for k, v in sorted(DOMAIN_PRESETS.items())},
            "named_domain_lists": {
                k: list(v) for k, v in sorted(self.base_policy.named_domain_lists.items())
            },
            "defaults": {
                "root": self.base_policy.root,
                "check_oob_paths": self.base_policy.check_oob_paths,
                "allowed_domain_presets": list(self.base_policy.allowed_domain_presets),
                "allowed_domains": list(self.base_policy.allowed_domains),
                "flagged_search_patterns": list(self.base_policy.flagged_search_patterns),
                "rollup_subagents": self.base_policy.rollup_subagents,
                "include_outputs": self.default_include_outputs,
                "include_thinking": self.default_include_thinking,
            },
        }

    def _watch_loop(self) -> None:
        tick = 0
        while not self._stop_event.wait(self.poll_interval):
            tick += 1
            try:
                self._poll_once(rediscover=(tick % 4 == 0))
            except Exception:
                # Watcher must never crash the server on transient file locks/deletions
                continue

    def _poll_once(self, *, rediscover: bool) -> None:
        with self._lock:
            if rediscover or not self._candidates:
                prev_top = self._candidates[0].uri if self._candidates else None
                cands = self.refresh_discovery(force=True)
                new_top = cands[0].uri if cands else None
                if new_top and new_top != prev_top:
                    top_sid = f"{cands[0].harness}:{cands[0].native_id}"
                    self._broadcast(
                        {
                            "type": "sessions_changed",
                            "latest_session_id": top_sid,
                        }
                    )

            # Check top candidate + any actively watched candidates for file changes
            to_check: list[SourceCandidate] = []
            seen_uris: set[str] = set()
            if self._candidates:
                to_check.append(self._candidates[0])
                seen_uris.add(self._candidates[0].uri)
            for uri in list(self._watched_mtimes):
                if uri in seen_uris:
                    continue
                for c in self._candidates:
                    if c.uri == uri:
                        to_check.append(c)
                        seen_uris.add(uri)
                        break

            for cand in to_check:
                changed, new_mtime, new_size = _check_candidate_changed(
                    cand, self._watched_mtimes.get(cand.uri)
                )
                if not changed:
                    continue
                cand.mtime_ns = new_mtime
                cand.file_size = new_size
                self._watched_mtimes[cand.uri] = (new_mtime, new_size)
                tr = get_translator(cand.harness)
                want_out = (
                    self.default_include_outputs
                    or cand.uri in self._ingested_with_outputs
                )
                want_th = (
                    self.default_include_thinking
                    or cand.uri in self._ingested_with_thinking
                )
                affected = tr.ingest(
                    cand,
                    self.store,
                    include_outputs=want_out,
                    include_thinking=want_th,
                )
                if affected:
                    self._broadcast(
                        {
                            "type": "session_updated",
                            "session_id": affected[0],
                            "mtime_ns": new_mtime,
                        }
                    )


def _check_candidate_changed(
    cand: SourceCandidate,
    prev: tuple[int, int] | None,
) -> tuple[bool, int, int]:
    path = cand.uri.split("#", 1)[0]
    try:
        st = os.stat(path)
    except OSError:
        return False, cand.mtime_ns, cand.file_size

    latest_mtime = st.st_mtime_ns
    total_size = st.st_size
    for sub in cand.related_uris:
        try:
            sub_st = os.stat(sub)
            if sub_st.st_mtime_ns > latest_mtime:
                latest_mtime = sub_st.st_mtime_ns
            total_size += sub_st.st_size
        except OSError:
            continue

    if prev is None:
        return False, latest_mtime, total_size
    return (latest_mtime, total_size) != prev, latest_mtime, total_size


def _session_label(cand: SourceCandidate, cwd: str | None, title: str | None) -> str:
    if title:
        return title
    if cwd:
        base = os.path.basename(cwd.rstrip("/"))
        if base:
            return base
    if cand.harness == "claude":
        # Parent dir is encoded project path, e.g. -Users-brigham-Projects-MyApp
        parent = Path(cand.uri).parent.name
        parts = [p for p in parent.split("-") if p]
        if parts:
            return parts[-1]
    return (cand.native_id or "session")[:16]


def _load_static_asset(name: str) -> tuple[bytes, str] | None:
    content_types = {
        "index.html": "text/html; charset=utf-8",
        "styles.css": "text/css; charset=utf-8",
        "app.js": "application/javascript; charset=utf-8",
    }
    if name not in content_types:
        return None
    asset = importlib_resources.files("turnwatch.web").joinpath(name)
    if not asset.is_file():
        return None
    return asset.read_bytes(), content_types[name]


def create_server(
    state: VisualizerState,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer bound to `host:port`."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            # Keep terminal output quiet unless debugging
            return

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/":
                self._serve_static("index.html")
                return
            if path in ("/styles.css", "/app.js"):
                self._serve_static(path.lstrip("/"))
                return
            if path == "/api/presets":
                self._send_json(HTTPStatus.OK, state.presets_payload())
                return
            if path == "/api/sessions":
                harness = _qs_first(qs, "harness")
                limit = _qs_int(qs, "limit", default=50, min_val=1, max_val=500)
                self._send_json(
                    HTTPStatus.OK,
                    {"sessions": state.list_sessions_payload(harness=harness, limit=limit)},
                )
                return
            if path == "/api/audit":
                self._handle_audit(qs)
                return
            if path == "/api/events":
                self._handle_sse()
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def _serve_static(self, name: str) -> None:
            loaded = _load_static_asset(name)
            if loaded is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "asset_not_found"})
                return
            body, ctype = loaded
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)

        def _handle_audit(self, qs: dict[str, list[str]]) -> None:
            session_id = _qs_first(qs, "session")
            last_only = _qs_bool(qs, "last", default=True)
            rollup = _qs_bool(qs, "rollup", default=state.base_policy.rollup_subagents)
            root_override = _qs_first(qs, "root")
            check_oob_paths = not _qs_bool(qs, "no_oob_paths", default=not state.base_policy.check_oob_paths)

            presets_raw = qs.get("preset")
            presets: tuple[str, ...] | None = None
            if presets_raw is not None:
                presets = tuple(p.strip() for p in presets_raw if p.strip())
            elif _qs_bool(qs, "clear_presets", default=False):
                presets = ()

            extra_domains = tuple(d.strip() for d in qs.get("domain", []) if d.strip())
            flag_patterns = tuple(p.strip() for p in qs.get("flag_search", []) if p.strip())
            include_outputs = _qs_bool(
                qs, "include_outputs", default=state.default_include_outputs
            )
            include_thinking = _qs_bool(
                qs, "include_thinking", default=state.default_include_thinking
            )

            try:
                payload = state.audit_payload(
                    session_id=session_id,
                    last_only=last_only,
                    rollup=rollup,
                    root_override=root_override,
                    check_oob_paths=check_oob_paths,
                    presets=presets,
                    extra_domains=extra_domains,
                    flag_patterns=flag_patterns,
                    include_outputs=include_outputs,
                    include_thinking=include_thinking,
                )
                self._send_json(HTTPStatus.OK, payload)
            except MissingRootError as exc:
                self._send_json(
                    HTTPStatus.UNPROCESSABLE_ENTITY,
                    {"error": "missing_root", "message": str(exc)},
                )
            except (FileNotFoundError, KeyError) as exc:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": "not_found", "message": str(exc)},
                )
            except ValueError as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "bad_request", "message": str(exc)},
                )

        def _handle_sse(self) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            q = state.subscribe()
            try:
                # Initial hello comment so the browser EventSource opens immediately
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while not state._stop_event.is_set():
                    try:
                        evt = q.get(timeout=15.0)
                        frame = f"event: {evt.get('type', 'update')}\ndata: {json.dumps(evt)}\n\n"
                        self.wfile.write(frame.encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                state.unsubscribe(q)

        def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)

    ThreadingHTTPServer.allow_reuse_address = True
    return ThreadingHTTPServer((host, port), Handler)


def _qs_first(qs: dict[str, list[str]], key: str) -> str | None:
    vals = qs.get(key)
    if not vals:
        return None
    v = vals[0].strip()
    return v if v else None


def _qs_bool(qs: dict[str, list[str]], key: str, *, default: bool) -> bool:
    raw = _qs_first(qs, key)
    if raw is None:
        return default
    return raw.lower() in ("1", "true", "yes", "on")


def _qs_int(qs: dict[str, list[str]], key: str, *, default: int, min_val: int, max_val: int) -> int:
    raw = _qs_first(qs, key)
    if raw is None:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(min_val, min(max_val, val))
