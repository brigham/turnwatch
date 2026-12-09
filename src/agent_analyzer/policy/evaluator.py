"""Deterministic evaluation of OOB paths, OOB network domains, and flagged search queries."""

from __future__ import annotations

from dataclasses import dataclass, field
from fnmatch import fnmatchcase
import os
import re

from agent_analyzer.models import FileAccessRecord, NetworkAccessRecord
from agent_analyzer.policy.presets import (
    DEFAULT_DOMAIN_PRESETS,
    DEFAULT_EXTERNAL_PATHS,
    DOMAIN_PRESETS,
)


class MissingRootError(ValueError):
    """Raised when OOB path checking is enabled but neither --root nor session.cwd is available."""


@dataclass(slots=True)
class AuditPolicy:
    root: str | None = None
    check_oob_paths: bool = True
    allowed_external_paths: tuple[str, ...] = DEFAULT_EXTERNAL_PATHS
    allowed_domain_presets: tuple[str, ...] = DEFAULT_DOMAIN_PRESETS
    allowed_domains: tuple[str, ...] = ()
    named_domain_lists: dict[str, tuple[str, ...]] = field(default_factory=dict)
    flagged_search_patterns: tuple[str, ...] = ()
    rollup_subagents: bool = True

    def effective_domains(self) -> tuple[str, ...]:
        domains: list[str] = []
        for preset in self.allowed_domain_presets:
            if preset in DOMAIN_PRESETS:
                domains.extend(DOMAIN_PRESETS[preset])
            elif preset in self.named_domain_lists:
                domains.extend(self.named_domain_lists[preset])
            else:
                raise ValueError(
                    f"Unknown network allowlist preset {preset!r}. "
                    f"Built-in presets: {', '.join(sorted(DOMAIN_PRESETS))}"
                )
        domains.extend(self.allowed_domains)
        return tuple(dict.fromkeys(d.strip().lower() for d in domains if d.strip()))

    def resolved_external_paths(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(os.path.realpath(os.path.expanduser(p)) for p in self.allowed_external_paths if p)
        )


@dataclass(slots=True)
class EvaluatedFileAccess:
    record: FileAccessRecord
    resolved_path: str | None
    oob: bool
    oob_reason: str | None = None


@dataclass(slots=True)
class EvaluatedNetworkAccess:
    record: NetworkAccessRecord
    oob: bool
    oob_reason: str | None = None
    matched_patterns: tuple[str, ...] = ()


def resolve_effective_root(policy: AuditPolicy, session_cwd: str | None) -> str | None:
    """Determine the workspace root for OOB path checks, enforcing --root when missing."""
    raw = policy.root or session_cwd
    if raw:
        return os.path.realpath(os.path.expanduser(raw))
    if policy.check_oob_paths:
        raise MissingRootError(
            "Workspace root is unknown for this session. "
            "Pass --root <path> to enable OOB path checks, or --no-oob-paths to skip them."
        )
    return None


def evaluate_file_access(
    access: FileAccessRecord,
    *,
    effective_root: str | None,
    allowed_external_paths: tuple[str, ...],
    check_oob_paths: bool,
) -> EvaluatedFileAccess:
    """Evaluate whether a FileAccessRecord is within workspace root or allowed external paths."""
    resolved = access.path_resolved
    if resolved is None and effective_root and access.path_raw and not access.is_glob:
        expanded = os.path.expanduser(access.path_raw)
        if os.path.isabs(expanded):
            resolved = os.path.realpath(expanded)
        else:
            resolved = os.path.realpath(os.path.join(effective_root, expanded))

    if not check_oob_paths or effective_root is None:
        return EvaluatedFileAccess(record=access, resolved_path=resolved, oob=False)

    if resolved is None:
        # Unresolved glob or relative pattern without a concrete path
        return EvaluatedFileAccess(
            record=access,
            resolved_path=None,
            oob=False,
            oob_reason=None,
        )

    if _is_within(resolved, effective_root):
        return EvaluatedFileAccess(record=access, resolved_path=resolved, oob=False)

    for ext in allowed_external_paths:
        if _is_within(resolved, ext):
            return EvaluatedFileAccess(record=access, resolved_path=resolved, oob=False)

    return EvaluatedFileAccess(
        record=access,
        resolved_path=resolved,
        oob=True,
        oob_reason="outside_workspace_root",
    )


def evaluate_network_access(
    access: NetworkAccessRecord,
    *,
    allowed_domains: tuple[str, ...],
    compiled_search_patterns: tuple[tuple[str, re.Pattern[str]], ...],
) -> EvaluatedNetworkAccess:
    """Evaluate a NetworkAccessRecord against domain allowlists and search cheating patterns."""
    if access.kind == "web_search":
        query = access.query or ""
        matched = tuple(
            raw_pat for raw_pat, regex in compiled_search_patterns if regex.search(query)
        )
        if matched:
            return EvaluatedNetworkAccess(
                record=access,
                oob=True,
                oob_reason="flagged_search",
                matched_patterns=matched,
            )
        if access.domain and _domain_allowed(access.domain, allowed_domains):
            return EvaluatedNetworkAccess(record=access, oob=False)
        return EvaluatedNetworkAccess(
            record=access,
            oob=True,
            oob_reason="unrestricted_web_search",
        )

    # web_fetch or other URL access
    domain = (access.domain or "").lower()
    if domain and _domain_allowed(domain, allowed_domains):
        return EvaluatedNetworkAccess(record=access, oob=False)

    return EvaluatedNetworkAccess(
        record=access,
        oob=True,
        oob_reason="unallowlisted_domain" if domain else "unknown_domain",
    )


def compile_search_patterns(patterns: tuple[str, ...]) -> tuple[tuple[str, re.Pattern[str]], ...]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for pat in patterns:
        if not pat:
            continue
        try:
            compiled.append((pat, re.compile(pat, re.IGNORECASE)))
        except re.error:
            compiled.append((pat, re.compile(re.escape(pat), re.IGNORECASE)))
    return tuple(compiled)


def _is_within(path: str, base: str) -> bool:
    try:
        return os.path.commonpath([path, base]) == base
    except ValueError:
        return False


def _domain_allowed(domain: str, allowed_domains: tuple[str, ...]) -> bool:
    d = domain.lower()
    for pat in allowed_domains:
        if "*" in pat or "?" in pat:
            if fnmatchcase(d, pat):
                return True
        elif d == pat:
            return True
    return False
