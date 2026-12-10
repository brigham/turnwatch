"""Base protocol for all harness translators."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

from agent_analyzer.models import SourceCandidate
from agent_analyzer.store.db import CanonicalStore
from agent_analyzer.translators.tracking import SchemaTracker


class HarnessTranslator(Protocol):
    """Contract implemented by every harness adapter."""

    name: str

    def discover(
        self,
        custom_dirs: Sequence[Path] = (),
        env: Mapping[str, str] | None = None,
    ) -> list[SourceCandidate]:
        """Discover candidate session sources (read-only), respecting env overrides."""
        ...

    def ingest(
        self,
        candidate: SourceCandidate,
        store: CanonicalStore,
        tracker: SchemaTracker | None = None,
        *,
        include_outputs: bool = False,
    ) -> list[str]:
        """Incrementally ingest from saved cursor to EOF; return affected session_ids."""
        ...
