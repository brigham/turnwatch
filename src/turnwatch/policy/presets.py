"""Built-in external path allowlists and network domain presets."""

from __future__ import annotations

import os
import tempfile

DEFAULT_EXTERNAL_PATHS: tuple[str, ...] = tuple(
    dict.fromkeys(
        p
        for p in (
            "/tmp",
            "/private/tmp",
            os.path.realpath(tempfile.gettempdir()),
        )
        if p
    )
)

DEFAULT_DOMAIN_PRESETS: tuple[str, ...] = ("package-managers",)

DOMAIN_PRESETS: dict[str, tuple[str, ...]] = {
    "package-managers": (
        # Python
        "pypi.org",
        "files.pythonhosted.org",
        # JavaScript / Node
        "registry.npmjs.org",
        "registry.yarnpkg.com",
        # Rust
        "crates.io",
        "static.crates.io",
        "index.crates.io",
        # Go
        "proxy.golang.org",
        "sum.golang.org",
        # Ruby
        "rubygems.org",
        # JVM
        "repo.maven.apache.org",
        "repo1.maven.org",
        "plugins.gradle.org",
        # Homebrew / system
        "formulae.brew.sh",
        "ghcr.io",
        # .NET / PHP / Dart / Swift
        "api.nuget.org",
        "packagist.org",
        "pub.dev",
    ),
    "vcs": (
        "github.com",
        "api.github.com",
        "raw.githubusercontent.com",
        "gitlab.com",
        "bitbucket.org",
        "codeberg.org",
    ),
    "docs": (
        "docs.python.org",
        "developer.mozilla.org",
        "doc.rust-lang.org",
        "docs.rs",
        "pkg.go.dev",
        "go.dev",
        "nodejs.org",
        "typescriptlang.org",
        "www.typescriptlang.org",
        "sqlite.org",
        "www.sqlite.org",
        "man7.org",
    ),
}
