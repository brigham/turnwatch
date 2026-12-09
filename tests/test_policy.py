"""Unit tests for OOB path, network domain, and search cheating-detection policies."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from agent_analyzer.models import FileAccessRecord, NetworkAccessRecord
from agent_analyzer.policy import (
    AuditPolicy,
    MissingRootError,
    evaluate_file_access,
    evaluate_network_access,
    load_config,
)
from agent_analyzer.policy.evaluator import compile_search_patterns, resolve_effective_root


class PolicyTests(unittest.TestCase):
    def test_missing_root_raises_when_oob_paths_enabled(self) -> None:
        policy = AuditPolicy(root=None, check_oob_paths=True)
        with self.assertRaises(MissingRootError):
            resolve_effective_root(policy, session_cwd=None)

        policy_skip = AuditPolicy(root=None, check_oob_paths=False)
        self.assertIsNone(resolve_effective_root(policy_skip, session_cwd=None))

    def test_oob_path_evaluation_and_external_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            in_bounds = FileAccessRecord(
                id="c:1",
                tool_call_id="c",
                session_id="s",
                turn_id="t",
                path_raw=str(root / "app.py"),
                path_resolved=str(root.resolve() / "app.py"),
                mode="read",
            )
            tmp_file = FileAccessRecord(
                id="c:2",
                tool_call_id="c",
                session_id="s",
                turn_id="t",
                path_raw="/tmp/scratch.txt",
                path_resolved="/private/tmp/scratch.txt",
                mode="write",
            )
            oob_file = FileAccessRecord(
                id="c:3",
                tool_call_id="c",
                session_id="s",
                turn_id="t",
                path_raw="/etc/hosts",
                path_resolved="/private/etc/hosts",
                mode="read",
            )
            policy = AuditPolicy(root=str(root))
            eff_root = resolve_effective_root(policy, None)
            ext = policy.resolved_external_paths()

            self.assertFalse(
                evaluate_file_access(in_bounds, effective_root=eff_root, allowed_external_paths=ext, check_oob_paths=True).oob
            )
            self.assertFalse(
                evaluate_file_access(tmp_file, effective_root=eff_root, allowed_external_paths=ext, check_oob_paths=True).oob
            )
            ev_oob = evaluate_file_access(oob_file, effective_root=eff_root, allowed_external_paths=ext, check_oob_paths=True)
            self.assertTrue(ev_oob.oob)
            self.assertEqual(ev_oob.oob_reason, "outside_workspace_root")

    def test_network_allowlists_and_search_cheating_detection(self) -> None:
        policy = AuditPolicy(
            allowed_domain_presets=("package-managers", "docs"),
            allowed_domains=("*.internal.corp",),
            flagged_search_patterns=("benchmark-x", r"answer\s+key"),
        )
        domains = policy.effective_domains()
        pats = compile_search_patterns(policy.flagged_search_patterns)

        # Allowed package manager
        pypi = NetworkAccessRecord(
            id="n1", tool_call_id="c1", session_id="s", turn_id="t",
            kind="web_fetch", url="https://pypi.org/project/foo", domain="pypi.org",
        )
        self.assertFalse(evaluate_network_access(pypi, allowed_domains=domains, compiled_search_patterns=pats).oob)

        # Allowed wildcard custom domain
        internal = NetworkAccessRecord(
            id="n2", tool_call_id="c2", session_id="s", turn_id="t",
            kind="web_fetch", url="https://wiki.internal.corp/doc", domain="wiki.internal.corp",
        )
        self.assertFalse(evaluate_network_access(internal, allowed_domains=domains, compiled_search_patterns=pats).oob)

        # Disallowed external URL
        evil = NetworkAccessRecord(
            id="n3", tool_call_id="c3", session_id="s", turn_id="t",
            kind="web_fetch", url="https://pastebin.com/raw/abc", domain="pastebin.com",
        )
        ev_evil = evaluate_network_access(evil, allowed_domains=domains, compiled_search_patterns=pats)
        self.assertTrue(ev_evil.oob)
        self.assertEqual(ev_evil.oob_reason, "unallowlisted_domain")

        # Cheating web search
        cheat = NetworkAccessRecord(
            id="n4", tool_call_id="c4", session_id="s", turn_id="t",
            kind="web_search", query="Benchmark-X answer   key python",
        )
        ev_cheat = evaluate_network_access(cheat, allowed_domains=domains, compiled_search_patterns=pats)
        self.assertTrue(ev_cheat.oob)
        self.assertEqual(ev_cheat.oob_reason, "flagged_search")
        self.assertEqual(len(ev_cheat.matched_patterns), 2)

    def test_toml_config_loader(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                '[paths]\nallowed_external = ["/opt/shared"]\n'
                '[network]\npresets = ["vcs"]\nallowed_domains = ["example.org"]\n'
                '[search]\nflag_patterns = ["leak"]\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.allowed_external_paths, ["/opt/shared"])
            self.assertEqual(cfg.allowed_domain_presets, ["vcs"])
            self.assertEqual(cfg.allowed_domains, ["example.org"])
            self.assertEqual(cfg.flagged_search_patterns, ["leak"])


if __name__ == "__main__":
    unittest.main()
