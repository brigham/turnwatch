"""Canonical data models shared across store, translators, policy, and reporters."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

CursorType = Literal["byte_offset", "rowid", "mtime_hash", "seq"]
ToolCategory = Literal[
    "file_read",
    "file_write",
    "file_search",
    "shell",
    "web_search",
    "web_fetch",
    "subagent",
    "other",
]
ToolStatus = Literal["pending", "ok", "error", "unknown"]
FileMode = Literal["read", "write", "create", "delete", "rename", "list", "search"]
NetworkKind = Literal["web_search", "web_fetch", "other"]
Confidence = Literal["exact", "inferred"]
AssistantMessageKind = Literal["response", "thinking"]


@dataclass(slots=True)
class SourceRecord:
    id: str
    harness: str
    uri: str
    cursor_type: CursorType
    cursor_value: str
    last_ingested_at: str
    native_id: str | None = None
    file_size: int | None = None
    mtime_ns: int | None = None


@dataclass(slots=True)
class SessionRecord:
    id: str
    harness: str
    native_id: str
    source_id: str
    root_session_id: str
    parent_session_id: str | None = None
    parent_turn_id: str | None = None
    parent_tool_call_id: str | None = None
    agent_role: str = "main"
    title: str | None = None
    cwd: str | None = None
    git_branch: str | None = None
    model: str | None = None
    permission_mode: str | None = None
    started_at: str | None = None
    updated_at: str | None = None


@dataclass(slots=True)
class TurnRecord:
    id: str
    session_id: str
    turn_index: int
    native_id: str | None = None
    prompt_text: str = ""
    metadata_json: str | None = None
    started_at: str | None = None
    ended_at: str | None = None


@dataclass(slots=True)
class ToolCallRecord:
    id: str
    session_id: str
    turn_id: str | None
    seq: int
    tool_name: str
    category: ToolCategory
    native_id: str | None = None
    args_json: str = "{}"
    args_summary: str = ""
    status: ToolStatus = "unknown"
    error_text: str | None = None
    output_text: str | None = None
    sandboxed: bool | None = None
    permission_decision: str | None = None
    permission_reason: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    duration_ms: int | None = None


@dataclass(slots=True)
class FileAccessRecord:
    id: str
    tool_call_id: str
    session_id: str
    turn_id: str | None
    path_raw: str
    mode: FileMode
    path_resolved: str | None = None
    is_glob: bool = False
    confidence: Confidence = "exact"


@dataclass(slots=True)
class NetworkAccessRecord:
    id: str
    tool_call_id: str
    session_id: str
    turn_id: str | None
    kind: NetworkKind
    url: str | None = None
    domain: str | None = None
    query: str | None = None
    confidence: Confidence = "exact"


@dataclass(slots=True)
class AssistantMessageRecord:
    id: str
    session_id: str
    turn_id: str | None
    seq: int
    after_tool_seq: int
    text: str
    kind: AssistantMessageKind = "response"
    native_id: str | None = None
    phase: str | None = None
    created_at: str | None = None


@dataclass(slots=True)
class UsageEventRecord:
    id: str
    session_id: str
    turn_id: str | None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float | None = None


@dataclass(slots=True)
class SourceCandidate:
    harness: str
    uri: str
    native_id: str | None
    mtime_ns: int
    file_size: int
    related_uris: list[str] = field(default_factory=list)
