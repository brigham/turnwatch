"""TOML configuration loader for user-defined OOB path, network, and search policies."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import tomllib


DEFAULT_CONFIG_PATH = Path.home() / ".config" / "agent-analyzer" / "config.toml"


@dataclass(slots=True)
class PolicyConfig:
    allowed_external_paths: list[str] = field(default_factory=list)
    replace_default_external_paths: bool = False
    allowed_domain_presets: list[str] = field(default_factory=list)
    replace_default_domain_presets: bool = False
    allowed_domains: list[str] = field(default_factory=list)
    flagged_search_patterns: list[str] = field(default_factory=list)
    named_domain_lists: dict[str, list[str]] = field(default_factory=dict)


def load_config(path: Path | None = None) -> PolicyConfig:
    """Load policy config from TOML. Returns empty defaults if default file does not exist."""
    if path is None:
        if not DEFAULT_CONFIG_PATH.is_file():
            return PolicyConfig()
        target = DEFAULT_CONFIG_PATH
    else:
        target = path
        if not target.is_file():
            raise FileNotFoundError(f"Config file not found: {target}")

    with target.open("rb") as fh:
        data = tomllib.load(fh)

    paths_cfg = data.get("paths", {})
    net_cfg = data.get("network", {})
    search_cfg = data.get("search", {})

    named_lists_raw = net_cfg.get("lists", {})
    named_lists: dict[str, list[str]] = {}
    if isinstance(named_lists_raw, dict):
        for name, domains in named_lists_raw.items():
            if isinstance(domains, list):
                named_lists[str(name)] = [str(d) for d in domains]

    return PolicyConfig(
        allowed_external_paths=[str(p) for p in paths_cfg.get("allowed_external", [])],
        replace_default_external_paths=bool(paths_cfg.get("replace_defaults", False)),
        allowed_domain_presets=[str(p) for p in net_cfg.get("presets", [])],
        replace_default_domain_presets=bool(net_cfg.get("replace_default_presets", False)),
        allowed_domains=[str(d) for d in net_cfg.get("allowed_domains", [])],
        flagged_search_patterns=[str(p) for p in search_cfg.get("flag_patterns", [])],
        named_domain_lists=named_lists,
    )
