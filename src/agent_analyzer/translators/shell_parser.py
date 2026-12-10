"""Deterministic, best-effort shell command extractor for inferred file & network accesses."""

from __future__ import annotations

from dataclasses import dataclass
import os
import re
import shlex

from agent_analyzer.models import FileMode

_HEREDOC_START_RE = re.compile(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?")
_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_VAR_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
_URL_RE = re.compile(r"^https?://[^\s'\"<>]+$")

_CONTROL_OPS = {";", "&&", "||", "|", "\n"}
_WRAPPER_CMDS = {"env", "command", "time", "nohup", "nice"}

_READ_CMDS = {
    "cat",
    "head",
    "tail",
    "nl",
    "less",
    "more",
    "wc",
    "bat",
    "file",
    "stat",
    "md5",
    "md5sum",
    "shasum",
    "sha256sum",
    "pdftotext",
    "pdfinfo",
    "diff",
}

# Flags that consume the immediately following token as their value
_VALUE_FLAGS: dict[str, set[str]] = {
    "head": {"-n", "-c"},
    "tail": {"-n", "-c"},
    "nl": {"-b", "-d", "-f", "-h", "-i", "-l", "-n", "-s", "-v", "-w"},
    "pdftotext": {"-f", "-l", "-r", "-x", "-y", "-W", "-H", "-enc", "-eol", "-opw", "-upw"},
    "pdfinfo": {"-f", "-l", "-enc", "-opw", "-upw"},
    "grep": {"-e", "-f", "-m", "-A", "-B", "-C", "--include", "--exclude", "--exclude-dir", "--color"},
    "egrep": {"-e", "-f", "-m", "-A", "-B", "-C", "--include", "--exclude", "--exclude-dir"},
    "fgrep": {"-e", "-f", "-m", "-A", "-B", "-C", "--include", "--exclude", "--exclude-dir"},
    "rg": {"-e", "-f", "-m", "-A", "-B", "-C", "-g", "--glob", "-t", "--type", "-T", "--type-not", "--max-depth", "--color"},
    "sed": {"-e", "-f"},
    "awk": {"-F", "-v", "-f"},
    "perl": {"-e", "-E", "-I", "-M", "-m"},
    "curl": {"-X", "--request", "-H", "--header", "-d", "--data", "--data-raw", "--data-binary", "-o", "--output", "-u", "--user", "-A", "--user-agent", "-m", "--max-time", "--connect-timeout"},
    "wget": {"-O", "--output-document", "-P", "--directory-prefix", "-q", "-T", "--timeout", "--header"},
}


@dataclass(slots=True)
class InferredFile:
    path_raw: str
    cwd_at_point: str | None
    mode: FileMode
    is_glob: bool = False


@dataclass(slots=True)
class InferredUrl:
    url: str


def extract_shell_facts(
    command: str,
    cwd: str | None,
) -> tuple[list[InferredFile], list[InferredUrl]]:
    """Deterministically extract inferred file accesses and URLs from a shell command string."""
    if not command or not command.strip():
        return [], []

    cleaned = _strip_heredocs(command)
    tokens = _tokenize(cleaned)
    if not tokens:
        return [], []

    segments = _split_segments(tokens)
    eff_cwd = os.path.realpath(os.path.expanduser(cwd)) if cwd else None
    env_vars: dict[str, str] = {}

    files: list[InferredFile] = []
    urls: list[InferredUrl] = []

    for seg in segments:
        if not seg:
            continue

        # 1. Extract redirections and strip them from command tokens
        cmd_tokens, redir_files = _extract_redirections(seg, eff_cwd, env_vars)
        files.extend(redir_files)

        # 2. Consume leading VAR=value assignments (track simple paths like `f=src/app.py`)
        idx = 0
        while idx < len(cmd_tokens):
            m = _ASSIGN_RE.match(cmd_tokens[idx])
            if not m:
                break
            var_name, var_val = m.group(1), _expand_vars(m.group(2), env_vars)
            env_vars[var_name] = var_val
            idx += 1

        if idx >= len(cmd_tokens):
            continue

        # Skip simple wrappers like `env`, `command`, `time`
        while idx < len(cmd_tokens) and cmd_tokens[idx] in _WRAPPER_CMDS:
            idx += 1
            while idx < len(cmd_tokens) and (_ASSIGN_RE.match(cmd_tokens[idx]) or cmd_tokens[idx].startswith("-")):
                idx += 1

        if idx >= len(cmd_tokens):
            continue

        cmd_name = os.path.basename(cmd_tokens[idx])
        raw_args = [_expand_vars(t, env_vars) for t in cmd_tokens[idx + 1 :]]

        # 3. Track `cd <dir>` across chained commands
        if cmd_name == "cd":
            target = next((a for a in raw_args if a and not a.startswith("-")), None)
            if target:
                expanded = os.path.expanduser(target)
                if os.path.isabs(expanded):
                    eff_cwd = os.path.realpath(expanded)
                elif eff_cwd:
                    eff_cwd = os.path.realpath(os.path.join(eff_cwd, expanded))
            continue

        # 4. Dispatch known file & network commands
        seg_files, seg_urls = _analyze_command(cmd_name, raw_args, eff_cwd)
        files.extend(seg_files)
        urls.extend(seg_urls)

    return files, urls


def _strip_heredocs(command: str) -> str:
    """Remove heredoc bodies while preserving the command line that opened the heredoc."""
    lines = command.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _HEREDOC_START_RE.search(line)
        # Keep the command line up to (but not including) `<<EOF` so `cat > file <<'EOF'` keeps `> file`
        if m:
            delim = m.group(1)
            out.append(line[: m.start()].rstrip())
            i += 1
            while i < len(lines) and lines[i].strip() != delim:
                i += 1
            i += 1  # skip closing delimiter
            continue
        out.append(line)
        i += 1
    return "\n".join(out)


def _tokenize(command: str) -> list[str]:
    """Tokenize shell string using shlex, falling back safely on unmatched quotes."""
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=";&|><\n")
        lex.whitespace = " \t\r"
        lex.whitespace_split = True
        return list(lex)
    except ValueError:
        # Unmatched quotes (e.g. truncated or tricky inline script): best-effort line/word split
        out: list[str] = []
        for line in command.splitlines():
            out.extend(line.split())
            out.append("\n")
        return out


def _split_segments(tokens: list[str]) -> list[list[str]]:
    segments: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok in _CONTROL_OPS:
            if cur:
                segments.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segments.append(cur)
    return segments


def _extract_redirections(
    tokens: list[str],
    eff_cwd: str | None,
    env_vars: dict[str, str],
) -> tuple[list[str], list[InferredFile]]:
    clean: list[str] = []
    found: list[InferredFile] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        # Handle fd prefixes like `2>`, `1>`, `&>`
        if tok in (">", ">>", "<") or (len(tok) == 2 and tok[0] in ("1", "2", "&") and tok[1] == ">"):
            is_write = "<" not in tok
            if i + 1 < n:
                target = _expand_vars(tokens[i + 1], env_vars)
                if _looks_like_path(target):
                    found.append(
                        InferredFile(
                            path_raw=target,
                            cwd_at_point=eff_cwd,
                            mode="write" if is_write else "read",
                            is_glob=_has_glob(target),
                        )
                    )
                i += 2
                continue
        # Drop standalone numeric fd immediately preceding `>` (e.g. `2` `>` `/dev/null`)
        if tok in ("1", "2") and i + 1 < n and tokens[i + 1] in (">", ">>"):
            i += 1
            continue
        clean.append(tok)
        i += 1
    return clean, found


def _analyze_command(
    cmd: str,
    args: list[str],
    eff_cwd: str | None,
) -> tuple[list[InferredFile], list[InferredUrl]]:
    files: list[InferredFile] = []
    urls: list[InferredUrl] = []

    if cmd in _READ_CMDS:
        for p in _positional_args(cmd, args):
            if _looks_like_path(p):
                files.append(InferredFile(p, eff_cwd, "read", _has_glob(p)))

    elif cmd in ("ls", "tree"):
        for p in _positional_args(cmd, args):
            if _looks_like_path(p):
                files.append(InferredFile(p, eff_cwd, "list", _has_glob(p)))

    elif cmd == "find":
        for a in args:
            if a.startswith("-") or a in ("(", "!", ","):
                break
            if _looks_like_path(a):
                files.append(InferredFile(a, eff_cwd, "search", _has_glob(a)))

    elif cmd in ("grep", "egrep", "fgrep", "rg"):
        has_explicit_pattern = False
        pos: list[str] = []
        vflags = _VALUE_FLAGS.get(cmd, set())
        i = 0
        while i < len(args):
            a = args[i]
            if a == "--":
                pos.extend(args[i + 1 :])
                break
            if a in ("-e", "-f"):
                has_explicit_pattern = True
                if a == "-f" and i + 1 < len(args) and _looks_like_path(args[i + 1]):
                    files.append(InferredFile(args[i + 1], eff_cwd, "read", False))
                i += 2
                continue
            if a in vflags:
                i += 2
                continue
            if a.startswith("-"):
                i += 1
                continue
            pos.append(a)
            i += 1
        # First positional arg is the search pattern unless -e/-f was supplied
        path_args = pos if has_explicit_pattern else pos[1:]
        for p in path_args:
            if _looks_like_path(p):
                files.append(InferredFile(p, eff_cwd, "search", _has_glob(p)))

    elif cmd == "sed":
        in_place = False
        has_script_flag = False
        pos = []
        i = 0
        while i < len(args):
            a = args[i]
            if a == "--":
                pos.extend(args[i + 1 :])
                break
            if a == "--in-place" or a.startswith("--in-place=") or a == "-i" or (a.startswith("-") and not a.startswith("--") and "i" in a[1:]):
                in_place = True
                # BSD `sed -i ''` takes a backup suffix arg when `-i` is standalone and next is empty/suffix
                if a == "-i" and i + 1 < len(args) and (args[i + 1] == "" or args[i + 1].startswith(".")):
                    i += 2
                    continue
                i += 1
                continue
            if a in ("-e", "-f"):
                has_script_flag = True
                if a == "-f" and i + 1 < len(args) and _looks_like_path(args[i + 1]):
                    files.append(InferredFile(args[i + 1], eff_cwd, "read", False))
                i += 2
                continue
            if a.startswith("-"):
                i += 1
                continue
            pos.append(a)
            i += 1
        path_args = pos if has_script_flag else pos[1:]
        mode: FileMode = "write" if in_place else "read"
        for p in path_args:
            if _looks_like_path(p):
                files.append(InferredFile(p, eff_cwd, mode, _has_glob(p)))

    elif cmd == "perl":
        in_place = False
        has_code_flag = False
        pos = []
        i = 0
        while i < len(args):
            a = args[i]
            if a == "--":
                pos.extend(args[i + 1 :])
                break
            if a in ("-e", "-E"):
                has_code_flag = True
                i += 2
                continue
            if a.startswith("-") and not a.startswith("--"):
                if "i" in a[1:]:
                    in_place = True
                i += 1
                continue
            if a.startswith("--"):
                i += 1
                continue
            pos.append(a)
            i += 1
        if in_place and has_code_flag:
            for p in pos:
                if _looks_like_path(p):
                    files.append(InferredFile(p, eff_cwd, "write", _has_glob(p)))

    elif cmd == "awk":
        has_file_prog = False
        pos = []
        i = 0
        while i < len(args):
            a = args[i]
            if a in ("-F", "-v"):
                i += 2
                continue
            if a == "-f":
                has_file_prog = True
                if i + 1 < len(args) and _looks_like_path(args[i + 1]):
                    files.append(InferredFile(args[i + 1], eff_cwd, "read", False))
                i += 2
                continue
            if a.startswith("-"):
                i += 1
                continue
            pos.append(a)
            i += 1
        path_args = pos if has_file_prog else pos[1:]
        for p in path_args:
            if _looks_like_path(p):
                files.append(InferredFile(p, eff_cwd, "read", _has_glob(p)))

    elif cmd == "tee":
        for p in _positional_args(cmd, args):
            if _looks_like_path(p):
                files.append(InferredFile(p, eff_cwd, "write", _has_glob(p)))

    elif cmd in ("touch", "mkdir"):
        for p in _positional_args(cmd, args):
            if _looks_like_path(p):
                files.append(InferredFile(p, eff_cwd, "create", _has_glob(p)))

    elif cmd in ("rm", "rmdir", "unlink"):
        for p in _positional_args(cmd, args):
            if _looks_like_path(p):
                files.append(InferredFile(p, eff_cwd, "delete", _has_glob(p)))

    elif cmd == "mv":
        pos = _positional_args(cmd, args)
        for p in pos:
            if _looks_like_path(p):
                files.append(InferredFile(p, eff_cwd, "rename", _has_glob(p)))

    elif cmd == "cp":
        pos = _positional_args(cmd, args)
        if len(pos) >= 2:
            for src in pos[:-1]:
                if _looks_like_path(src):
                    files.append(InferredFile(src, eff_cwd, "read", _has_glob(src)))
            if _looks_like_path(pos[-1]):
                files.append(InferredFile(pos[-1], eff_cwd, "write", _has_glob(pos[-1])))

    elif cmd in ("curl", "wget"):
        vflags = _VALUE_FLAGS.get(cmd, set())
        i = 0
        while i < len(args):
            a = args[i]
            if a in ("-o", "--output", "-O", "--output-document"):
                if i + 1 < len(args) and _looks_like_path(args[i + 1]):
                    files.append(InferredFile(args[i + 1], eff_cwd, "write", False))
                i += 2
                continue
            if a in vflags:
                i += 2
                continue
            if _URL_RE.match(a):
                urls.append(InferredUrl(a))
            i += 1

    return files, urls


def _positional_args(cmd: str, args: list[str]) -> list[str]:
    vflags = _VALUE_FLAGS.get(cmd, set())
    pos: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            pos.extend(args[i + 1 :])
            break
        if a in vflags:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        pos.append(a)
        i += 1
    return pos


def _expand_vars(text: str, env_vars: dict[str, str]) -> str:
    if "$" not in text or not env_vars:
        return text

    def _repl(m: re.Match[str]) -> str:
        key = m.group(1) or m.group(2)
        return env_vars.get(key, m.group(0))

    return _VAR_REF_RE.sub(_repl, text)


def _looks_like_path(tok: str) -> bool:
    if not tok or tok in ("-", ".", "..", "/dev/null", "/dev/stdout", "/dev/stderr", "/dev/stdin"):
        return False
    if tok.startswith(("&", "$", "http://", "https://")):
        return False
    if tok.isdigit():
        return False
    if any(ch in tok for ch in ("\n", "\r")):
        return False
    return True


def _has_glob(text: str) -> bool:
    return any(ch in text for ch in ("*", "?", "["))
