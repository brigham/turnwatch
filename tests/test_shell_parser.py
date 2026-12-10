"""Unit tests for deterministic shell command file & network extraction."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from agent_analyzer.translators.facts import extract_facts
from agent_analyzer.translators.shell_parser import extract_shell_facts


class ShellParserTests(unittest.TestCase):
    def test_heredoc_redirection_and_var_expansion_perl_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            cmd = (
                "set -e\n"
                "f=core/manifest/manifest.go\n"
                "perl -0pi -e 's/old/new/' $f\n"
                "cat > core/migrations/new.go <<'EOF'\n"
                "package migrations\n"
                "cat /etc/passwd\n"
                "EOF\n"
            )
            files, urls = extract_shell_facts(cmd, str(repo))
            self.assertEqual(urls, [])
            modes = {(f.mode, f.path_raw) for f in files}
            self.assertIn(("write", "core/manifest/manifest.go"), modes)
            self.assertIn(("write", "core/migrations/new.go"), modes)
            # Heredoc body must NOT be parsed as commands
            self.assertNotIn(("read", "/etc/passwd"), modes)

    def test_cd_tracking_for_relative_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            sub = base / "other_project"
            sub.mkdir()
            cmd = f"cd {sub} && cat App.svelte && grep -n nav lib/nav.ts"
            files, nets = extract_facts(
                tool_call_id="c1",
                session_id="s1",
                turn_id="t1",
                tool_name="Bash",
                category="shell",
                args={"command": cmd},
                cwd=str(base / "repo"),
            )
            self.assertEqual(nets, [])
            resolved = {(f.mode, f.path_resolved, f.confidence) for f in files}
            self.assertIn(("read", os.path.realpath(sub / "App.svelte"), "inferred"), resolved)
            self.assertIn(("search", os.path.realpath(sub / "lib/nav.ts"), "inferred"), resolved)

    def test_sed_inplace_vs_read_and_rm_cp_mv(self) -> None:
        files, _ = extract_shell_facts(
            "sed -n '1,20p' a.py && sed -i '' 's/x/y/' b.py && cp c.py d.py && rm old.py",
            "/repo",
        )
        got = {(f.mode, f.path_raw) for f in files}
        self.assertIn(("read", "a.py"), got)
        self.assertIn(("write", "b.py"), got)
        self.assertIn(("read", "c.py"), got)
        self.assertIn(("write", "d.py"), got)
        self.assertIn(("delete", "old.py"), got)

    def test_curl_and_wget_urls_and_output_files(self) -> None:
        files, nets = extract_facts(
            tool_call_id="c2",
            session_id="s1",
            turn_id="t1",
            tool_name="run_command",
            category="shell",
            args={"CommandLine": "curl -fsSL https://example.com/data.json -o /tmp/data.json"},
            cwd="/repo",
        )
        self.assertEqual(len(nets), 1)
        self.assertEqual(nets[0].domain, "example.com")
        self.assertEqual(nets[0].confidence, "inferred")
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].mode, "write")
        self.assertEqual(files[0].path_raw, "/tmp/data.json")


if __name__ == "__main__":
    unittest.main()
