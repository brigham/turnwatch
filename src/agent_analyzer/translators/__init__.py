"""Harness translator registry and multi-harness discovery coordinator."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from agent_analyzer.models import SourceCandidate
from agent_analyzer.translators.antigravity import AntigravityTranslator
from agent_analyzer.translators.base import HarnessTranslator
from agent_analyzer.translators.claude import ClaudeTranslator
from agent_analyzer.translators.codex import CodexTranslator
from agent_analyzer.translators.gemini import GeminiTranslator
from agent_analyzer.translators.opencode import OpenCodeTranslator

_REGISTRY: dict[str, HarnessTranslator] = {
    "antigravity": AntigravityTranslator(),
    "claude": ClaudeTranslator(),
    "codex": CodexTranslator(),
    "gemini": GeminiTranslator(),
    "opencode": OpenCodeTranslator(),
}


def get_translator(harness: str) -> HarnessTranslator:
    key = harness.strip().lower()
    if key not in _REGISTRY:
        available = ", ".join(sorted(_REGISTRY))
        raise ValueError(f"Unknown or unimplemented harness {harness!r}. Available: {available}")
    return _REGISTRY[key]


def available_harnesses() -> tuple[str, ...]:
    return tuple(sorted(_REGISTRY))


def discover_candidates(
    *,
    harness: str | None = None,
    custom_dirs: Sequence[Path] = (),
    env: Mapping[str, str] | None = None,
) -> list[SourceCandidate]:
    """Discover session candidates across one or all registered harnesses, newest first."""
    translators = (
        [get_translator(harness)] if harness else [_REGISTRY[k] for k in sorted(_REGISTRY)]
    )
    candidates: list[SourceCandidate] = []
    for tr in translators:
        candidates.extend(tr.discover(custom_dirs=custom_dirs, env=env))
    candidates.sort(key=lambda c: c.mtime_ns, reverse=True)
    return candidates
