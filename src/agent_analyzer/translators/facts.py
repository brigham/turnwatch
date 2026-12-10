"""Shared tool categorization, path resolution, and file/network fact extraction."""

from __future__ import annotations

import json
import os
from typing import Any
from urllib.parse import urlparse

from agent_analyzer.models import (
    FileAccessRecord,
    FileMode,
    NetworkAccessRecord,
    ToolCategory,
)
from agent_analyzer.translators.shell_parser import extract_shell_facts

# Canonical category mapping across harnesses (lowercased tool names)
_TOOL_CATEGORIES: dict[str, ToolCategory] = {
    # File reads
    "read": "file_read",
    "read_file": "file_read",
    "view_file": "file_read",
    "view_file_outline": "file_read",
    "view_code_item": "file_read",
    "notebookread": "file_read",
    # File writes
    "write": "file_write",
    "write_file": "file_write",
    "write_to_file": "file_write",
    "edit": "file_write",
    "edit_file": "file_write",
    "multiedit": "file_write",
    "replace_file_content": "file_write",
    "multi_replace_file_content": "file_write",
    "notebookedit": "file_write",
    "apply_patch": "file_write",
    "replace": "file_write",
    # File search / listing
    "glob": "file_search",
    "grep": "file_search",
    "ls": "file_search",
    "list_dir": "file_search",
    "list_directory": "file_search",
    "find_by_name": "file_search",
    "grep_search": "file_search",
    # Shell
    "bash": "shell",
    "run_command": "shell",
    "run_shell_command": "shell",
    "local_shell_call": "shell",
    "shell": "shell",
    "exec": "shell",
    "exec_command": "shell",
    "write_stdin": "shell",
    # Web search
    "websearch": "web_search",
    "web_search": "web_search",
    "search_web": "web_search",
    "google_web_search": "web_search",
    "web__run": "web_search",
    # Web fetch
    "webfetch": "web_fetch",
    "web_fetch": "web_fetch",
    "read_url_content": "web_fetch",
    "fetch_url": "web_fetch",
    # Subagents
    "agent": "subagent",
    "task": "subagent",
    "invoke_subagent": "subagent",
    "subagent": "subagent",
}

_WRITE_CREATE_TOOLS = {"write", "write_file", "write_to_file"}
_SEARCH_LIST_TOOLS = {"ls", "list_dir", "list_directory"}


def categorize_tool(tool_name: str) -> tuple[ToolCategory, bool]:
    """Return (category, is_known) for a harness tool name."""
    key = tool_name.strip().lower()
    if key in _TOOL_CATEGORIES:
        return _TOOL_CATEGORIES[key], True
    return "other", False


def resolve_path(path_raw: str, cwd: str | None) -> str | None:
    """Resolve `path_raw` deterministically using `cwd` if relative."""
    if not path_raw:
        return None
    expanded = os.path.expanduser(path_raw)
    if os.path.isabs(expanded):
        return os.path.realpath(expanded)
    if cwd:
        joined = os.path.join(os.path.expanduser(cwd), expanded)
        return os.path.realpath(joined)
    return None


def extract_domain(url_or_domain: str | None) -> str | None:
    """Extract lowercased hostname without port from a URL or bare domain."""
    if not url_or_domain:
        return None
    raw = url_or_domain.strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    host = parsed.hostname
    return host.lower() if host else None


def summarize_args(tool_name: str, category: ToolCategory, args: dict[str, Any]) -> str:
    """Create a deterministic 1-line summary of tool arguments for display & FTS."""
    if category == "shell":
        cmd = args.get("command") or args.get("CommandLine") or args.get("cmd") or args.get("chars") or ""
        return _truncate(str(cmd).replace("\n", " "), 160)
    if category in ("file_read", "file_write"):
        if tool_name.strip().lower() == "apply_patch":
            patch_text = args.get("patch") or args.get("input") or ""
            if isinstance(patch_text, str):
                paths = [p for _, p in parse_apply_patch_paths(patch_text)]
                if paths:
                    return _truncate(", ".join(paths), 160)
        path = (
            args.get("file_path")
            or args.get("filePath")
            or args.get("path")
            or args.get("Path")
            or args.get("TargetFile")
            or args.get("notebook_path")
            or ""
        )
        return _truncate(str(path), 160)
    if category == "file_search":
        pattern = args.get("pattern") or args.get("Pattern") or args.get("Query") or ""
        path = args.get("path") or args.get("SearchPath") or args.get("DirectoryPath") or ""
        if pattern and path:
            return _truncate(f"{pattern} in {path}", 160)
        return _truncate(str(pattern or path), 160)
    if category == "web_search":
        if "queries" in args or "urls" in args:
            parts = [*(str(q) for q in (args.get("queries") or [])), *(str(u) for u in (args.get("urls") or []))]
            if parts:
                return _truncate(" | ".join(parts), 160)
        query = args.get("query") or args.get("q") or ""
        domain = args.get("domain") or ""
        return _truncate(f"{query} (domain={domain})" if domain else str(query), 160)
    if category == "web_fetch":
        url = args.get("url") or args.get("Url") or ""
        return _truncate(str(url), 160)
    if category == "subagent":
        desc = args.get("description") or args.get("Role") or args.get("subagent_type") or ""
        return _truncate(str(desc), 160)
    # Fallback: compact JSON
    if not args:
        return ""
    return _truncate(json.dumps(args, ensure_ascii=False, sort_keys=True), 160)


def extract_facts(
    *,
    tool_call_id: str,
    session_id: str,
    turn_id: str | None,
    tool_name: str,
    category: ToolCategory,
    args: dict[str, Any],
    cwd: str | None,
) -> tuple[list[FileAccessRecord], list[NetworkAccessRecord]]:
    """Extract normalized FileAccessRecord and NetworkAccessRecord rows from a tool call."""
    files: list[FileAccessRecord] = []
    nets: list[NetworkAccessRecord] = []
    key = tool_name.strip().lower()

    if category == "file_read":
        path_raw = (
            args.get("file_path")
            or args.get("filePath")
            or args.get("path")
            or args.get("Path")
            or args.get("AbsolutePath")
            or args.get("notebook_path")
        )
        if isinstance(path_raw, str) and path_raw:
            files.append(
                FileAccessRecord(
                    id=f"{tool_call_id}:file:0",
                    tool_call_id=tool_call_id,
                    session_id=session_id,
                    turn_id=turn_id,
                    path_raw=path_raw,
                    path_resolved=resolve_path(path_raw, cwd),
                    mode="read",
                    is_glob=False,
                )
            )

    elif category == "file_write":
        if key == "apply_patch":
            patch_text = args.get("patch") or args.get("input") or ""
            if isinstance(patch_text, str):
                for idx, (mode, path_raw) in enumerate(parse_apply_patch_paths(patch_text)):
                    files.append(
                        FileAccessRecord(
                            id=f"{tool_call_id}:file:{idx}",
                            tool_call_id=tool_call_id,
                            session_id=session_id,
                            turn_id=turn_id,
                            path_raw=path_raw,
                            path_resolved=resolve_path(path_raw, cwd),
                            mode=mode,
                            is_glob=False,
                        )
                    )
        else:
            path_raw = (
                args.get("file_path")
                or args.get("filePath")
                or args.get("path")
                or args.get("Path")
                or args.get("TargetFile")
                or args.get("notebook_path")
            )
            if isinstance(path_raw, str) and path_raw:
                mode: FileMode = "create" if key in _WRITE_CREATE_TOOLS else "write"
                files.append(
                    FileAccessRecord(
                        id=f"{tool_call_id}:file:0",
                        tool_call_id=tool_call_id,
                        session_id=session_id,
                        turn_id=turn_id,
                        path_raw=path_raw,
                        path_resolved=resolve_path(path_raw, cwd),
                        mode=mode,
                        is_glob=False,
                    )
                )

    elif category == "file_search":
        path_raw = (
            args.get("path")
            or args.get("dir_path")
            or args.get("SearchPath")
            or args.get("SearchDirectory")
            or args.get("DirectoryPath")
        )
        pattern = args.get("pattern") or args.get("Pattern")
        target = path_raw if isinstance(path_raw, str) and path_raw else None
        if target:
            mode = "list" if key in _SEARCH_LIST_TOOLS else "search"
            files.append(
                FileAccessRecord(
                    id=f"{tool_call_id}:file:0",
                    tool_call_id=tool_call_id,
                    session_id=session_id,
                    turn_id=turn_id,
                    path_raw=target,
                    path_resolved=resolve_path(target, cwd),
                    mode=mode,
                    is_glob=False,
                )
            )
        elif isinstance(pattern, str) and pattern and ("/" in pattern or os.sep in pattern):
            files.append(
                FileAccessRecord(
                    id=f"{tool_call_id}:file:0",
                    tool_call_id=tool_call_id,
                    session_id=session_id,
                    turn_id=turn_id,
                    path_raw=pattern,
                    path_resolved=resolve_path(pattern, cwd) if not _has_glob(pattern) else None,
                    mode="search",
                    is_glob=_has_glob(pattern),
                )
            )

    elif category == "web_search":
        ordinal = 0
        # Support batched web__run ({queries: [...], urls: [...]}) as well as single query
        queries_list = args.get("queries")
        if isinstance(queries_list, list):
            for q in queries_list:
                if isinstance(q, str) and q:
                    nets.append(
                        NetworkAccessRecord(
                            id=f"{tool_call_id}:net:{ordinal}",
                            tool_call_id=tool_call_id,
                            session_id=session_id,
                            turn_id=turn_id,
                            kind="web_search",
                            url=None,
                            domain=None,
                            query=q,
                        )
                    )
                    ordinal += 1
        urls_list = args.get("urls")
        if isinstance(urls_list, list):
            for u in urls_list:
                if isinstance(u, str) and u:
                    nets.append(
                        NetworkAccessRecord(
                            id=f"{tool_call_id}:net:{ordinal}",
                            tool_call_id=tool_call_id,
                            session_id=session_id,
                            turn_id=turn_id,
                            kind="web_fetch",
                            url=u,
                            domain=extract_domain(u),
                            query=None,
                        )
                    )
                    ordinal += 1
        if ordinal == 0:
            query = args.get("query") or args.get("q")
            domain_raw = args.get("domain") or args.get("allowed_domains")
            domain = None
            if isinstance(domain_raw, str):
                domain = extract_domain(domain_raw)
            elif isinstance(domain_raw, list) and len(domain_raw) == 1 and isinstance(domain_raw[0], str):
                domain = extract_domain(domain_raw[0])
            if isinstance(query, str) and query:
                nets.append(
                    NetworkAccessRecord(
                        id=f"{tool_call_id}:net:0",
                        tool_call_id=tool_call_id,
                        session_id=session_id,
                        turn_id=turn_id,
                        kind="web_search",
                        url=None,
                        domain=domain,
                        query=query,
                    )
                )

    elif category == "web_fetch":
        url = args.get("url") or args.get("Url")
        if isinstance(url, str) and url:
            nets.append(
                NetworkAccessRecord(
                    id=f"{tool_call_id}:net:0",
                    tool_call_id=tool_call_id,
                    session_id=session_id,
                    turn_id=turn_id,
                    kind="web_fetch",
                    url=url,
                    domain=extract_domain(url),
                    query=None,
                )
            )

    elif category == "shell":
        cmd = args.get("command") or args.get("CommandLine") or args.get("cmd")
        if isinstance(cmd, str) and cmd.strip():
            eff_cwd = args.get("workdir") or args.get("working_directory") or cwd
            inferred_files, inferred_urls = extract_shell_facts(
                cmd, eff_cwd if isinstance(eff_cwd, str) else cwd
            )
            seen_files: set[tuple[str, str]] = set()
            for inf in inferred_files:
                resolved = (
                    resolve_path(inf.path_raw, inf.cwd_at_point)
                    if not inf.is_glob
                    else None
                )
                dedup_key = (inf.mode, resolved or inf.path_raw)
                if dedup_key in seen_files:
                    continue
                seen_files.add(dedup_key)
                files.append(
                    FileAccessRecord(
                        id=f"{tool_call_id}:file:{len(files)}",
                        tool_call_id=tool_call_id,
                        session_id=session_id,
                        turn_id=turn_id,
                        path_raw=inf.path_raw,
                        path_resolved=resolved,
                        mode=inf.mode,
                        is_glob=inf.is_glob,
                        confidence="inferred",
                    )
                )

            seen_urls: set[str] = set()
            for u in inferred_urls:
                if u.url in seen_urls:
                    continue
                seen_urls.add(u.url)
                nets.append(
                    NetworkAccessRecord(
                        id=f"{tool_call_id}:net:{len(nets)}",
                        tool_call_id=tool_call_id,
                        session_id=session_id,
                        turn_id=turn_id,
                        kind="web_fetch",
                        url=u.url,
                        domain=extract_domain(u.url),
                        query=None,
                        confidence="inferred",
                    )
                )

    return files, nets


def parse_apply_patch_paths(patch_text: str) -> list[tuple[FileMode, str]]:
    """Extract (mode, path) entries from Codex/OpenAI `apply_patch` payloads."""
    results: list[tuple[FileMode, str]] = []
    prefixes: tuple[tuple[str, FileMode], ...] = (
        ("*** Update File: ", "write"),
        ("*** Add File: ", "create"),
        ("*** Delete File: ", "delete"),
        ("*** Move to: ", "rename"),
    )
    for line in patch_text.splitlines():
        for prefix, mode in prefixes:
            if line.startswith(prefix):
                path = line[len(prefix) :].strip()
                if path:
                    results.append((mode, path))
                break
    return results


def _has_glob(text: str) -> bool:
    return any(ch in text for ch in ("*", "?", "["))


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 1] + "…"


DEFAULT_MAX_OUTPUT_CHARS = 16_384


def cap_output(raw: Any, *, max_chars: int = DEFAULT_MAX_OUTPUT_CHARS) -> str | None:
    """Normalize and bound a tool output body for optional storage."""
    if raw is None:
        return None
    if isinstance(raw, str):
        text = raw
    elif isinstance(raw, list):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        text = "\n".join(parts) if parts else json.dumps(raw, ensure_ascii=False)
    else:
        text = json.dumps(raw, ensure_ascii=False)

    if not text:
        return None
    if len(text) <= max_chars:
        return text
    dropped = len(text) - max_chars
    return f"{text[:max_chars]}\n… [truncated {dropped} chars]"
