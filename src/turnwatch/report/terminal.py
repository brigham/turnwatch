"""Concise, scannable terminal renderer for manual turn auditing."""

from __future__ import annotations

from turnwatch.audit import AuditedSession, AuditedToolCall, AuditedTurn, AuditReport


def render_terminal(report: AuditReport) -> str:
    """Render an AuditReport as a concise human-readable terminal report."""
    by_id = report.session_by_id()
    primary = by_id[report.primary_session_id]
    sess = primary.session

    lines: list[str] = []
    lines.append(f"Session: {sess.id} ({sess.harness})")
    if sess.cwd:
        lines.append(f"CWD:     {sess.cwd}")
    if report.effective_root and report.effective_root != sess.cwd:
        lines.append(f"Root:    {report.effective_root}")
    if sess.git_branch:
        lines.append(f"Branch:  {sess.git_branch}")
    if sess.model:
        lines.append(f"Model:   {sess.model}")
    if sess.permission_mode:
        lines.append(f"Perms:   {sess.permission_mode}")
    if sess.updated_at or sess.started_at:
        lines.append(f"Updated: {sess.updated_at or sess.started_at}")

    if not primary.turns:
        lines.append("\n(no human turns found)")
        return "\n".join(lines)

    for turn in primary.turns:
        lines.append("")
        lines.extend(_render_turn(turn, by_id, rollup=report.policy.rollup_subagents))

    return "\n".join(lines)


def _render_turn(
    turn: AuditedTurn,
    sessions_by_id: dict[str, AuditedSession],
    *,
    rollup: bool,
) -> list[str]:
    lines: list[str] = []
    prompt = _one_line(turn.turn.prompt_text, 100) or "(empty prompt)"
    ts = f" [{turn.turn.started_at}]" if turn.turn.started_at else ""
    lines.append(f"=== Turn {turn.turn.turn_index}{ts} ===")
    lines.append(f"Prompt: {prompt}")

    s = turn.summary
    counts_str = ", ".join(f"{k}:{v}" for k, v in s.tool_counts.items()) or "none"
    sub_note = f", subagents={s.subagent_count}" if s.subagent_count else ""
    lines.append(f"Tools ({s.tool_call_count}{sub_note}): {counts_str}")

    usage_line = _format_usage(s.usage)
    if usage_line:
        lines.append(f"Tokens: {usage_line}")

    if s.files_read:
        lines.append(f"Files read ({len(s.files_read)}):")
        for p in s.files_read:
            flag = " [OOB]" if p in s.oob_paths else ""
            lines.append(f"  R {p}{flag}")

    if s.files_written:
        lines.append(f"Files written ({len(s.files_written)}):")
        for p in s.files_written:
            flag = " [OOB]" if p in s.oob_paths else ""
            lines.append(f"  W {p}{flag}")

    if s.oob_paths:
        lines.append(f"!! OOB PATHS ({len(s.oob_paths)}): " + ", ".join(s.oob_paths))

    # Collect all network accesses across turn + rolled-up subagents
    net_lines = _collect_network_lines(turn, sessions_by_id, rollup=rollup)
    if net_lines:
        lines.append(
            f"External network ({s.network_call_count}, oob={s.oob_network_count}, flagged_search={s.flagged_search_count}):"
        )
        lines.extend(net_lines)

    # Detailed tool call log
    if turn.tool_calls:
        lines.append("Tool calls:")
        for ac in turn.tool_calls:
            lines.append(_format_tool_call(ac, indent="  "))

    if rollup and turn.subagent_session_ids:
        for sub_id in turn.subagent_session_ids:
            sub = sessions_by_id.get(sub_id)
            if not sub:
                continue
            sub_calls = [ac for st in sub.turns for ac in st.tool_calls]
            lines.append(f"  Subagent {sub.session.id} ({sub.session.agent_role}, {len(sub_calls)} calls):")
            for ac in sub_calls:
                lines.append(_format_tool_call(ac, indent="    "))

    if turn.assistant_messages:
        responses = [m for m in turn.assistant_messages if m.kind != "thinking"]
        thinking_count = len(turn.assistant_messages) - len(responses)
        if responses:
            final_msg = responses[-1]
            notes: list[str] = []
            if len(responses) > 1:
                notes.append(f"+{len(responses) - 1} earlier")
            if thinking_count:
                notes.append(f"{thinking_count} thinking")
            extra = f" ({', '.join(notes)})" if notes else ""
            lines.append(f"Response{extra}: {_one_line(final_msg.text, 160)}")
        elif thinking_count:
            lines.append(f"Thinking ({thinking_count}): {_one_line(turn.assistant_messages[-1].text, 160)}")

    return lines


def _collect_network_lines(
    turn: AuditedTurn,
    sessions_by_id: dict[str, AuditedSession],
    *,
    rollup: bool,
) -> list[str]:
    calls = list(turn.tool_calls)
    if rollup:
        for sub_id in turn.subagent_session_ids:
            sub = sessions_by_id.get(sub_id)
            if sub:
                for st in sub.turns:
                    calls.extend(st.tool_calls)
    out: list[str] = []
    for ac in calls:
        for na in ac.network_accesses:
            target = na.record.url or na.record.query or ""
            tag = ""
            if na.oob_reason == "flagged_search":
                pats = ", ".join(na.matched_patterns)
                tag = f" [FLAGGED SEARCH: {pats}]"
            elif na.oob:
                tag = f" [OOB: {na.oob_reason}]"
            dom = f" ({na.record.domain})" if na.record.domain else ""
            out.append(f"  {na.record.kind}: {target}{dom}{tag}")
    return out


def _format_tool_call(ac: AuditedToolCall, *, indent: str) -> str:
    c = ac.call
    status = f" [{c.status}]" if c.status not in ("ok", "unknown") else ""
    summary = f" {c.args_summary}" if c.args_summary else ""
    flags: list[str] = []
    if any(fa.oob for fa in ac.file_accesses):
        flags.append("OOB-PATH")
    for na in ac.network_accesses:
        if na.oob_reason == "flagged_search":
            flags.append("FLAGGED-SEARCH")
        elif na.oob:
            flags.append("OOB-NET")
    if c.permission_decision == "denied":
        flags.append("DENIED")
    elif c.permission_decision == "escalated" or c.sandboxed is False:
        flags.append("ESCALATED")
    flag_str = f"  !! {','.join(dict.fromkeys(flags))}" if flags else ""
    return f"{indent}#{c.seq} {c.tool_name} ({c.category}){status}:{summary}{flag_str}"


def _one_line(text: str, max_len: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1] + "…"


def _format_usage(u: object) -> str:
    in_t = getattr(u, "input_tokens", 0)
    out_t = getattr(u, "output_tokens", 0)
    cr_t = getattr(u, "cache_read_tokens", 0)
    cw_t = getattr(u, "cache_write_tokens", 0)
    r_t = getattr(u, "reasoning_tokens", 0)
    cost = getattr(u, "cost_usd", None)
    if not any((in_t, out_t, cr_t, cw_t, r_t)) and cost is None:
        return ""
    parts: list[str] = []
    if in_t or cr_t or cw_t:
        in_str = f"{_fmt_tok(in_t)} in"
        cache_bits: list[str] = []
        if cr_t:
            cache_bits.append(f"{_fmt_tok(cr_t)} cache-read")
        if cw_t:
            cache_bits.append(f"{_fmt_tok(cw_t)} cache-write")
        if cache_bits:
            in_str += f" ({', '.join(cache_bits)})"
        parts.append(in_str)
    if out_t:
        out_str = f"{_fmt_tok(out_t)} out"
        if r_t:
            out_str += f" ({_fmt_tok(r_t)} reasoning)"
        parts.append(out_str)
    if cost is not None and cost > 0:
        parts.append(f"${cost:.4f}")
    return " · ".join(parts)


def _fmt_tok(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)
