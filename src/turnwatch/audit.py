"""Audit engine: queries CanonicalStore, rolls up subagents, and evaluates OOB policies."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field

from turnwatch.models import (
    AssistantMessageRecord,
    SessionRecord,
    ToolCallRecord,
    TurnRecord,
    UsageEventRecord,
)
from turnwatch.policy.evaluator import (
    AuditPolicy,
    EvaluatedFileAccess,
    EvaluatedNetworkAccess,
    compile_search_patterns,
    evaluate_file_access,
    evaluate_network_access,
    resolve_effective_root,
)
from turnwatch.store.db import CanonicalStore


@dataclass(slots=True)
class AuditedToolCall:
    call: ToolCallRecord
    file_accesses: list[EvaluatedFileAccess] = field(default_factory=list)
    network_accesses: list[EvaluatedNetworkAccess] = field(default_factory=list)


@dataclass(slots=True)
class UsageSummary:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float | None = None

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
        )


@dataclass(slots=True)
class TurnSummary:
    tool_call_count: int = 0
    tool_counts: dict[str, int] = field(default_factory=dict)
    files_read: list[str] = field(default_factory=list)
    files_written: list[str] = field(default_factory=list)
    oob_paths: list[str] = field(default_factory=list)
    network_call_count: int = 0
    oob_network_count: int = 0
    flagged_search_count: int = 0
    subagent_count: int = 0
    escalated_count: int = 0
    denied_count: int = 0
    usage: UsageSummary = field(default_factory=UsageSummary)


@dataclass(slots=True)
class AuditedTurn:
    turn: TurnRecord
    tool_calls: list[AuditedToolCall] = field(default_factory=list)
    assistant_messages: list[AssistantMessageRecord] = field(default_factory=list)
    subagent_session_ids: list[str] = field(default_factory=list)
    summary: TurnSummary = field(default_factory=TurnSummary)


@dataclass(slots=True)
class AuditedSession:
    session: SessionRecord
    turns: list[AuditedTurn] = field(default_factory=list)


@dataclass(slots=True)
class AuditReport:
    policy: AuditPolicy
    effective_root: str | None
    primary_session_id: str
    sessions: list[AuditedSession] = field(default_factory=list)
    schema_warnings: list[str] = field(default_factory=list)

    def session_by_id(self) -> dict[str, AuditedSession]:
        return {s.session.id: s for s in self.sessions}


def audit_session(
    store: CanonicalStore,
    session_id: str,
    policy: AuditPolicy,
    *,
    last_only: bool = False,
    turn_index: int | None = None,
    schema_warnings: list[str] | None = None,
) -> AuditReport:
    """Build a complete, policy-evaluated AuditReport for a session (and rolled-up subagents)."""
    primary = store.get_session(session_id)
    if primary is None:
        raise KeyError(f"Session not found: {session_id}")

    effective_root = resolve_effective_root(policy, primary.cwd)
    allowed_ext = policy.resolved_external_paths()
    allowed_domains = policy.effective_domains()
    compiled_search = compile_search_patterns(policy.flagged_search_patterns)

    primary_turns = store.get_turns(
        session_id,
        last_only=last_only,
        turn_index=turn_index,
    )

    # Collect descendant subagents per turn when roll-up is enabled
    turn_subagents: dict[str, list[SessionRecord]] = {}
    all_sessions_ordered: list[SessionRecord] = [primary]
    seen_session_ids: set[str] = {primary.id}

    if policy.rollup_subagents:
        for turn in primary_turns:
            descendants = store.get_descendant_sessions(turn.id)
            turn_subagents[turn.id] = descendants
            for sub in descendants:
                if sub.id not in seen_session_ids:
                    seen_session_ids.add(sub.id)
                    all_sessions_ordered.append(sub)

    # Fetch turns for all subagent sessions
    session_turns_map: dict[str, list[TurnRecord]] = {primary.id: primary_turns}
    all_turn_ids: list[str] = [t.id for t in primary_turns]
    for sub in all_sessions_ordered[1:]:
        sub_turns = store.get_turns(sub.id)
        session_turns_map[sub.id] = sub_turns
        all_turn_ids.extend(t.id for t in sub_turns)

    # Fetch tool calls and derived facts in bulk
    all_calls = store.get_tool_calls_for_turns(all_turn_ids)
    # Also include any tool calls on subagent sessions that might have turn_id=None
    sub_ids = [s.id for s in all_sessions_ordered[1:]]
    if sub_ids:
        seen_call_ids = {c.id for c in all_calls}
        for c in store.get_tool_calls_for_sessions(sub_ids):
            if c.id not in seen_call_ids:
                all_calls.append(c)
                seen_call_ids.add(c.id)

    call_ids = [c.id for c in all_calls]
    file_accesses = store.get_file_accesses_for_calls(call_ids)
    net_accesses = store.get_network_accesses_for_calls(call_ids)
    asst_messages = store.get_assistant_messages_for_turns(all_turn_ids)
    msgs_by_turn: dict[str, list[AssistantMessageRecord]] = defaultdict(list)
    for am in asst_messages:
        if am.turn_id:
            msgs_by_turn[am.turn_id].append(am)

    usage_events = store.get_usage_events_for_turns(all_turn_ids)
    if sub_ids:
        seen_usage_ids = {u.id for u in usage_events}
        for u in store.get_usage_events_for_sessions(sub_ids):
            if u.id not in seen_usage_ids:
                usage_events.append(u)
                seen_usage_ids.add(u.id)
    usage_by_turn: dict[str, list[UsageEventRecord]] = defaultdict(list)
    usage_by_session: dict[str, list[UsageEventRecord]] = defaultdict(list)
    for u in usage_events:
        if u.turn_id:
            usage_by_turn[u.turn_id].append(u)
        usage_by_session[u.session_id].append(u)

    files_by_call: dict[str, list[EvaluatedFileAccess]] = defaultdict(list)
    for fa in file_accesses:
        files_by_call[fa.tool_call_id].append(
            evaluate_file_access(
                fa,
                effective_root=effective_root,
                allowed_external_paths=allowed_ext,
                check_oob_paths=policy.check_oob_paths,
            )
        )

    nets_by_call: dict[str, list[EvaluatedNetworkAccess]] = defaultdict(list)
    for na in net_accesses:
        nets_by_call[na.tool_call_id].append(
            evaluate_network_access(
                na,
                allowed_domains=allowed_domains,
                compiled_search_patterns=compiled_search,
            )
        )

    calls_by_turn: dict[str, list[AuditedToolCall]] = defaultdict(list)
    orphan_calls_by_session: dict[str, list[AuditedToolCall]] = defaultdict(list)
    for call in all_calls:
        audited_call = AuditedToolCall(
            call=call,
            file_accesses=files_by_call.get(call.id, []),
            network_accesses=nets_by_call.get(call.id, []),
        )
        if call.turn_id:
            calls_by_turn[call.turn_id].append(audited_call)
        else:
            orphan_calls_by_session[call.session_id].append(audited_call)

    # Build AuditedSession objects (subagents first so we can aggregate into parent turns)
    audited_by_session: dict[str, AuditedSession] = {}
    for sess in all_sessions_ordered[1:]:
        audited_turns: list[AuditedTurn] = []
        for turn in session_turns_map.get(sess.id, []):
            t_calls = calls_by_turn.get(turn.id, [])
            audited_turns.append(
                AuditedTurn(
                    turn=turn,
                    tool_calls=t_calls,
                    assistant_messages=msgs_by_turn.get(turn.id, []),
                    subagent_session_ids=[],
                    summary=_summarize_calls(
                        t_calls,
                        subagent_count=0,
                        usage_events=usage_by_turn.get(turn.id, []),
                    ),
                )
            )
        if orphan_calls_by_session.get(sess.id):
            synth_turn = TurnRecord(
                id=f"{sess.id}:turn:0",
                session_id=sess.id,
                turn_index=0,
                prompt_text="",
                started_at=sess.started_at,
                ended_at=sess.updated_at,
            )
            o_calls = orphan_calls_by_session[sess.id]
            audited_turns.insert(
                0,
                AuditedTurn(
                    turn=synth_turn,
                    tool_calls=o_calls,
                    subagent_session_ids=[],
                    summary=_summarize_calls(o_calls, subagent_count=0),
                ),
            )
        audited_by_session[sess.id] = AuditedSession(session=sess, turns=audited_turns)

    # Build primary session turns with rolled-up summaries
    primary_audited_turns: list[AuditedTurn] = []
    for turn in primary_turns:
        t_calls = calls_by_turn.get(turn.id, [])
        desc_sessions = turn_subagents.get(turn.id, [])
        desc_ids = [s.id for s in desc_sessions]

        rollup_calls = list(t_calls)
        rollup_usage = list(usage_by_turn.get(turn.id, []))
        if policy.rollup_subagents:
            for sub_id in desc_ids:
                sub_audited = audited_by_session.get(sub_id)
                if sub_audited:
                    for st in sub_audited.turns:
                        rollup_calls.extend(st.tool_calls)
                rollup_usage.extend(usage_by_session.get(sub_id, []))

        primary_audited_turns.append(
            AuditedTurn(
                turn=turn,
                tool_calls=t_calls,
                assistant_messages=msgs_by_turn.get(turn.id, []),
                subagent_session_ids=desc_ids,
                summary=_summarize_calls(
                    rollup_calls,
                    subagent_count=len(desc_ids),
                    usage_events=rollup_usage,
                ),
            )
        )

    audited_sessions = [
        AuditedSession(session=primary, turns=primary_audited_turns),
        *(audited_by_session[s.id] for s in all_sessions_ordered[1:]),
    ]

    return AuditReport(
        policy=policy,
        effective_root=effective_root,
        primary_session_id=primary.id,
        sessions=audited_sessions,
        schema_warnings=list(schema_warnings or ()),
    )


def _summarize_calls(
    calls: list[AuditedToolCall],
    *,
    subagent_count: int,
    usage_events: list[UsageEventRecord] | None = None,
) -> TurnSummary:
    tool_counts: Counter[str] = Counter()
    files_read: list[str] = []
    files_written: list[str] = []
    oob_paths: list[str] = []
    seen_read: set[str] = set()
    seen_written: set[str] = set()
    seen_oob: set[str] = set()

    net_count = 0
    oob_net_count = 0
    flagged_search_count = 0
    escalated_count = 0
    denied_count = 0

    for ac in calls:
        tool_counts[ac.call.tool_name] += 1
        if ac.call.permission_decision == "denied":
            denied_count += 1
        elif ac.call.permission_decision == "escalated" or ac.call.sandboxed is False:
            escalated_count += 1
        for fa in ac.file_accesses:
            display_path = fa.resolved_path or fa.record.path_raw
            if fa.record.mode in ("read", "list", "search"):
                if display_path not in seen_read:
                    seen_read.add(display_path)
                    files_read.append(display_path)
            else:
                if display_path not in seen_written:
                    seen_written.add(display_path)
                    files_written.append(display_path)
            if fa.oob and display_path not in seen_oob:
                seen_oob.add(display_path)
                oob_paths.append(display_path)

        for na in ac.network_accesses:
            net_count += 1
            if na.oob:
                oob_net_count += 1
            if na.oob_reason == "flagged_search":
                flagged_search_count += 1

    usage = _summarize_usage(usage_events or [])
    return TurnSummary(
        tool_call_count=len(calls),
        tool_counts=dict(sorted(tool_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        files_read=files_read,
        files_written=files_written,
        oob_paths=oob_paths,
        network_call_count=net_count,
        oob_network_count=oob_net_count,
        flagged_search_count=flagged_search_count,
        subagent_count=subagent_count,
        escalated_count=escalated_count,
        denied_count=denied_count,
        usage=usage,
    )


def _summarize_usage(events: list[UsageEventRecord]) -> UsageSummary:
    in_t = out_t = cr_t = cw_t = r_t = 0
    cost: float | None = None
    seen: set[str] = set()
    for ev in events:
        if ev.id in seen:
            continue
        seen.add(ev.id)
        in_t += ev.input_tokens
        out_t += ev.output_tokens
        cr_t += ev.cache_read_tokens
        cw_t += ev.cache_write_tokens
        r_t += ev.reasoning_tokens
        if ev.cost_usd is not None:
            cost = (cost or 0.0) + ev.cost_usd
    return UsageSummary(
        input_tokens=in_t,
        output_tokens=out_t,
        cache_read_tokens=cr_t,
        cache_write_tokens=cw_t,
        reasoning_tokens=r_t,
        cost_usd=round(cost, 6) if cost is not None else None,
    )
