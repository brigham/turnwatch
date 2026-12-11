"""Canonical flat-sessions JSON exporter (`schema_version: "1.0"`)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any

from turnwatch.audit import AuditedSession, AuditedToolCall, AuditedTurn, AuditReport

JSON_SCHEMA_VERSION = "1.0"


def export_json(report: AuditReport) -> dict[str, Any]:
    """Convert an AuditReport into the canonical `schema_version: "1.0"` JSON structure."""
    p = report.policy
    return {
        "schema_version": JSON_SCHEMA_VERSION,
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "policy": {
            "root": report.effective_root,
            "check_oob_paths": p.check_oob_paths,
            "allowed_external_paths": list(p.resolved_external_paths()),
            "allowed_domain_presets": list(p.allowed_domain_presets),
            "allowed_domains_custom": list(p.allowed_domains),
            "flagged_search_patterns": list(p.flagged_search_patterns),
            "rollup_subagents": p.rollup_subagents,
        },
        "sessions": [_serialize_session(s) for s in report.sessions],
    }


def _serialize_session(audited: AuditedSession) -> dict[str, Any]:
    s = audited.session
    return {
        "id": s.id,
        "harness": s.harness,
        "native_id": s.native_id,
        "title": s.title,
        "cwd": s.cwd,
        "git_branch": s.git_branch,
        "model": s.model,
        "permission_mode": s.permission_mode,
        "agent_role": s.agent_role,
        "root_session_id": s.root_session_id,
        "parent_session_id": s.parent_session_id,
        "parent_turn_id": s.parent_turn_id,
        "parent_tool_call_id": s.parent_tool_call_id,
        "started_at": s.started_at,
        "updated_at": s.updated_at,
        "turns": [_serialize_turn(t) for t in audited.turns],
    }


def _serialize_turn(audited: AuditedTurn) -> dict[str, Any]:
    t = audited.turn
    sm = audited.summary
    metadata = None
    if t.metadata_json:
        try:
            metadata = json.loads(t.metadata_json)
        except Exception:
            metadata = None
    return {
        "id": t.id,
        "turn_index": t.turn_index,
        "prompt_text": t.prompt_text,
        "metadata": metadata,
        "started_at": t.started_at,
        "ended_at": t.ended_at,
        "subagent_session_ids": list(audited.subagent_session_ids),
        "summary": {
            "tool_call_count": sm.tool_call_count,
            "tool_counts": dict(sm.tool_counts),
            "files_read": list(sm.files_read),
            "files_written": list(sm.files_written),
            "oob_paths": list(sm.oob_paths),
            "network_call_count": sm.network_call_count,
            "oob_network_count": sm.oob_network_count,
            "flagged_search_count": sm.flagged_search_count,
            "subagent_count": sm.subagent_count,
            "escalated_count": sm.escalated_count,
            "denied_count": sm.denied_count,
            "usage": {
                "input_tokens": sm.usage.input_tokens,
                "output_tokens": sm.usage.output_tokens,
                "cache_read_tokens": sm.usage.cache_read_tokens,
                "cache_write_tokens": sm.usage.cache_write_tokens,
                "reasoning_tokens": sm.usage.reasoning_tokens,
                "cost_usd": sm.usage.cost_usd,
            },
        },
        "tool_calls": [_serialize_tool_call(c) for c in audited.tool_calls],
        "assistant_messages": [
            {
                "id": m.id,
                "seq": m.seq,
                "after_tool_seq": m.after_tool_seq,
                "kind": m.kind,
                "phase": m.phase,
                "text": m.text,
                "created_at": m.created_at,
            }
            for m in audited.assistant_messages
        ],
    }


def _serialize_tool_call(audited: AuditedToolCall) -> dict[str, Any]:
    c = audited.call
    try:
        args_obj = json.loads(c.args_json)
    except Exception:
        args_obj = {}
    return {
        "id": c.id,
        "session_id": c.session_id,
        "seq": c.seq,
        "native_id": c.native_id,
        "tool_name": c.tool_name,
        "category": c.category,
        "args": args_obj,
        "args_summary": c.args_summary,
        "status": c.status,
        "error_text": c.error_text,
        "output_text": c.output_text,
        "sandboxed": c.sandboxed,
        "permission_decision": c.permission_decision,
        "permission_reason": c.permission_reason,
        "started_at": c.started_at,
        "ended_at": c.ended_at,
        "duration_ms": c.duration_ms,
        "file_accesses": [
            {
                "path_raw": fa.record.path_raw,
                "path_resolved": fa.resolved_path,
                "mode": fa.record.mode,
                "is_glob": fa.record.is_glob,
                "confidence": fa.record.confidence,
                "oob": fa.oob,
                "oob_reason": fa.oob_reason,
            }
            for fa in audited.file_accesses
        ],
        "network_accesses": [
            {
                "kind": na.record.kind,
                "url": na.record.url,
                "domain": na.record.domain,
                "query": na.record.query,
                "confidence": na.record.confidence,
                "oob": na.oob,
                "oob_reason": na.oob_reason,
                "matched_patterns": list(na.matched_patterns),
            }
            for na in audited.network_accesses
        ],
    }
