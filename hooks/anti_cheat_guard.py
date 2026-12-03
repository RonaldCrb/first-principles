#!/usr/bin/env python3
"""Portable cross-runtime PreToolUse anti-cheating guard for Antigravity and Claude Code."""
from __future__ import annotations

import json
import os
import pathlib
import posixpath
import re
import shlex
import sys
import urllib.parse

MAX_CMD_LEN = 262_144
MAX_SHELL_DEPTH = 3
MAX_EXISTING_FILE_BYTES = 2 * 1024 * 1024

URI_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]+:")
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*")

SHELL_PREFIXES = frozenset({"command", "time", "nohup", "builtin", "exec", "!"})
SHELL_BINARIES = frozenset({"sh", "bash", "zsh", "dash", "ksh"})

GIT_GLOBAL_VALUE_FLAGS = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}
)
GIT_NO_VERIFY_SUBCMDS = frozenset({"commit", "merge", "rebase", "push", "cherry-pick"})
GIT_LONG_VALUE_FLAGS = frozenset(
    {
        "--message",
        "--file",
        "--reuse-message",
        "--reedit-message",
        "--fixup",
        "--squash",
        "--author",
        "--date",
        "--cleanup",
        "--template",
        "--trailer",
        "--pathspec-from-file",
        "--strategy",
        "--strategy-option",
        "--into-name",
        "--onto",
        "--exec",
        "--empty",
        "--whitespace",
        "--mainline",
        "--repo",
        "--receive-pack",
        "--push-option",
    }
)
GIT_SHORT_VALUE_CHARS = {
    "commit": "mFCctU",
    "merge": "mFsX",
    "rebase": "sXx",
    "cherry-pick": "mX",
    "push": "o",
}

AGY_EDIT_TOOLS = frozenset(
    {"write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content"}
)
CLAUDE_EDIT_TOOLS = frozenset({"Write", "Edit", "MultiEdit"})
PATH_ARG_KEYS = ("Path", "path", "TargetFile", "file_path", "target_file")

DOC_EXTS = frozenset({".md", ".markdown", ".txt", ".rst", ".adoc"})
TEST_FILE_RE = re.compile(r"(?:_test|\.test|\.spec|tests?)\.[a-z0-9]+$", re.IGNORECASE)
TEST_DIR_NAMES = frozenset({"tests", "__tests__", "test", "spec"})

SKIP_MARKER_RE = re.compile(
    r"@pytest\.mark\.skip(?:if)?\b"
    r"|@unittest\.skip(?:If|Unless)?\b"
    r"|\bpytest\.skip\s*\("
    r"|\bself\.skipTest\s*\("
    r"|\b(?:it|test|describe)\.skip\s*\("
    r"|\bx(?:it|test|describe)\s*\("
    r"|\bt\.Skip(?:f|Now)?\s*\("
    r"|#\[\s*ignore(?:\s*=|\s*\])"
    r"|@(?:Disabled|Ignore)\b"
)


def _unwrap_arg(val: object) -> str:
    if not isinstance(val, str):
        return ""
    cur = val
    for _ in range(8):
        stripped = cur.strip()
        if len(stripped) >= 2 and stripped.startswith('"') and stripped.endswith('"'):
            try:
                decoded = json.loads(stripped)
            except Exception:
                break
            if isinstance(decoded, str):
                cur = decoded
                continue
        break
    return cur


def _extract_local_path(raw_path: str) -> str | None:
    text = raw_path.strip()
    if not text:
        return None
    if URI_SCHEME_RE.match(text):
        try:
            parsed = urllib.parse.urlparse(text)
        except ValueError:
            return None
        if parsed.scheme.lower() != "file" or parsed.netloc.lower() not in ("", "localhost"):
            return None
        text = urllib.parse.unquote(parsed.path)
        if os.name == "nt" and re.match(r"^/[a-zA-Z]:", text):
            text = text[1:]
        if not text:
            return None
    return text


def _safe_resolve(raw_path: str, strict: bool = False) -> pathlib.Path | None:
    text = _extract_local_path(raw_path)
    if text is None:
        return None
    try:
        return pathlib.Path(text).resolve(strict=strict)
    except (OSError, RuntimeError, ValueError):
        if strict:
            return None
        try:
            return pathlib.Path(os.path.abspath(text))
        except Exception:
            return None


def _resolve_workspace_root(payload: dict) -> pathlib.Path | None:
    raw_ws = payload.get("workspacePaths")
    if isinstance(raw_ws, list):
        for entry in raw_ws:
            if isinstance(entry, str) and entry.strip():
                resolved = _safe_resolve(entry, strict=True)
                if resolved is not None and resolved.is_dir():
                    return resolved
    raw_cwd = payload.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        resolved = _safe_resolve(raw_cwd, strict=True)
        if resolved is not None and resolved.is_dir():
            return resolved
    try:
        cwd = pathlib.Path.cwd().resolve()
        return cwd.parent if cwd.name in (".agents", ".claude") else cwd
    except (OSError, RuntimeError, ValueError):
        return None


def _is_within(child: pathlib.Path, parent: pathlib.Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _neutral(is_claude: bool) -> None:
    if not is_claude:
        print("{}")
    sys.exit(0)


def _deny(is_claude: bool, reason: str) -> None:
    if is_claude:
        out = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
    else:
        out = {"decision": "deny", "reason": reason}
    print(json.dumps(out))
    sys.exit(0)


def _ask(is_claude: bool, reason: str) -> None:
    if is_claude:
        out = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "ask",
                "permissionDecisionReason": reason,
            }
        }
    else:
        out = {"decision": "force_ask", "reason": reason}
    print(json.dumps(out))
    sys.exit(0)


def _split_shell_segments(cmd: str) -> list[str]:
    """Split a shell string on unquoted &&, ||, ;, |, and newlines in O(n)."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(cmd)

    while i < n:
        ch = cmd[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            buf.append(ch)
            i += 1
            continue
        if ch == "\\":
            escaped = True
            buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == '"':
                in_double = False
            buf.append(ch)
            i += 1
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == "\n" or ch == ";":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf.clear()
            i += 1
            continue
        if ch in ("&", "|"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf.clear()
            if i + 1 < n and cmd[i + 1] == ch:
                i += 2
            else:
                i += 1
            continue
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _tokenize_segment(seg: str) -> list[str]:
    try:
        return shlex.split(seg, comments=True)
    except ValueError:
        return seg.split()


def _targets_main_branch(refspec: str) -> bool:
    clean = refspec.lstrip("+")
    if ":" in clean:
        clean = clean.split(":", 1)[1]
    return clean in {"main", "master", "refs/heads/main", "refs/heads/master"}


def _check_git_tokens(args: list[str]) -> str | None:
    i = 0
    n = len(args)
    while i < n:
        tok = args[i]
        if tok in GIT_GLOBAL_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-") and tok != "--":
            i += 1
            continue
        break

    if i >= n:
        return None

    subcmd = args[i]
    rest = args[i + 1 :]
    if subcmd not in GIT_NO_VERIFY_SUBCMDS:
        return None

    short_value_chars = GIT_SHORT_VALUE_CHARS.get(subcmd, "")
    past_double_dash = False
    skip_next = False
    force_flag = False
    force_lease = False
    all_or_mirror = False
    positionals: list[str] = []
    explicit_targets: list[str] = []

    for tok in rest:
        if skip_next:
            skip_next = False
            continue
        if past_double_dash:
            positionals.append(tok)
            continue
        if tok == "--":
            past_double_dash = True
            continue
        if tok == "--no-verify":
            return f"Blocked git {subcmd} --no-verify (skipping git verification hooks is prohibited)."
        if subcmd == "push":
            if tok == "--force":
                force_flag = True
                continue
            if tok == "--no-force":
                force_flag = False
                continue
            if tok == "--force-with-lease":
                force_lease = True
                continue
            if tok.startswith("--force-with-lease="):
                force_lease = True
                lease_spec = tok.split("=", 1)[1]
                if lease_spec:
                    explicit_targets.append(lease_spec.split(":", 1)[0])
                continue
            if tok == "--no-force-with-lease":
                force_lease = False
                continue
            if tok in ("--all", "--mirror"):
                all_or_mirror = True
                continue
        if tok.startswith("--"):
            if "=" not in tok and tok in GIT_LONG_VALUE_FLAGS:
                skip_next = True
            continue
        if tok.startswith("-") and len(tok) > 1:
            for idx, ch in enumerate(tok[1:]):
                if ch in short_value_chars:
                    if idx == len(tok) - 2:
                        skip_next = True
                    break
                if subcmd == "commit" and ch == "n":
                    return "Blocked git commit -n (skipping git verification hooks is prohibited)."
                if subcmd == "push" and ch == "f":
                    force_flag = True
            continue
        positionals.append(tok)

    if subcmd == "push" and (force_flag or force_lease):
        targets = list(explicit_targets)
        if len(positionals) >= 2:
            targets.extend(positionals[1:])
        else:
            for pos in positionals:
                if ":" in pos or pos.startswith("+"):
                    targets.append(pos)
        if all_or_mirror or any(_targets_main_branch(t) for t in targets):
            return "Blocked force-push to main/master (overwriting protected branch history is prohibited)."
    return None


def _check_shell_command(cmd: str, depth: int = 0) -> str | None:
    if not cmd or depth > MAX_SHELL_DEPTH:
        return None
    capped = cmd[:MAX_CMD_LEN]
    for seg in _split_shell_segments(capped):
        tokens = _tokenize_segment(seg)
        while tokens:
            head = tokens[0]
            if ENV_ASSIGN_RE.match(head) or head in SHELL_PREFIXES:
                tokens = tokens[1:]
                continue
            base = posixpath.basename(head)
            if base == "env":
                tokens = tokens[1:]
                while tokens:
                    t = tokens[0]
                    if t in ("-i", "--ignore-environment"):
                        tokens = tokens[1:]
                    elif t in ("-u", "--unset", "-C", "--chdir", "-P") and len(tokens) >= 2:
                        tokens = tokens[2:]
                    elif t == "-S" and len(tokens) >= 2:
                        tokens = _tokenize_segment(tokens[1]) + tokens[2:]
                        break
                    elif t.startswith("-"):
                        tokens = tokens[1:]
                    elif ENV_ASSIGN_RE.match(t):
                        tokens = tokens[1:]
                    else:
                        break
                continue
            if base == "eval" and len(tokens) > 1:
                reason = _check_shell_command(" ".join(tokens[1:]), depth + 1)
                if reason:
                    return reason
                break
            if base in SHELL_BINARIES:
                idx = 1
                ran_sub = False
                while idx < len(tokens):
                    t = tokens[idx]
                    if t == "--":
                        idx += 1
                        break
                    if t.startswith("-") and not t.startswith("--") and "c" in t[1:]:
                        if idx + 1 < len(tokens):
                            reason = _check_shell_command(tokens[idx + 1], depth + 1)
                            if reason:
                                return reason
                        ran_sub = True
                        break
                    idx += 1
                if ran_sub:
                    break
                tokens = tokens[idx:]
                continue
            if base == "git":
                reason = _check_git_tokens(tokens[1:])
                if reason:
                    return reason
            break
    return None


def _extract_path(args: dict) -> str:
    for key in PATH_ARG_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return _unwrap_arg(val)
    return ""


def _is_test_file(raw_path: str) -> bool:
    local = _extract_local_path(raw_path) or raw_path
    norm = local.replace("\\", "/")
    base = posixpath.basename(norm).lower()
    if not base:
        return False
    _, ext = posixpath.splitext(base)
    if ext in DOC_EXTS:
        return False
    if base.startswith("test_") or TEST_FILE_RE.search(base):
        return True
    parts = [p.lower() for p in norm.split("/") if p]
    return any(part in TEST_DIR_NAMES for part in parts[:-1])


def _count_skips(text: str) -> int:
    return len(SKIP_MARKER_RE.findall(text)) if text else 0


def _read_existing_within_workspace(raw_path: str, ws_root: pathlib.Path | None) -> str | None:
    if ws_root is None:
        return None
    local = _extract_local_path(raw_path)
    if local is None:
        return None
    p = pathlib.Path(local)
    candidate = p if p.is_absolute() else ws_root / p
    try:
        if candidate.is_symlink():
            return None
        resolved = candidate.resolve(strict=True)
        if not _is_within(resolved, ws_root) or not resolved.is_file():
            return None
        if resolved.stat().st_size > MAX_EXISTING_FILE_BYTES:
            return None
        return resolved.read_text(encoding="utf-8", errors="ignore")
    except (OSError, RuntimeError, ValueError):
        return None


def _check_test_edit(tool_name: str, args: dict, ws_root: pathlib.Path | None) -> str | None:
    raw_path = _extract_path(args)
    if not raw_path or not _is_test_file(raw_path):
        return None

    chunks: list[tuple[str, str]] = []
    if tool_name == "edit_file" and isinstance(args.get("Edits"), list):
        for item in args["Edits"]:
            if isinstance(item, dict):
                chunks.append((_unwrap_arg(item.get("Target", "")), _unwrap_arg(item.get("Replacement", ""))))
    elif tool_name == "edit_file":
        chunks.append((_unwrap_arg(args.get("Target", "")), _unwrap_arg(args.get("Replacement", ""))))
    elif tool_name == "Edit":
        chunks.append((_unwrap_arg(args.get("old_string", "")), _unwrap_arg(args.get("new_string", ""))))
    elif tool_name == "MultiEdit" and isinstance(args.get("edits"), list):
        for item in args["edits"]:
            if isinstance(item, dict):
                chunks.append((_unwrap_arg(item.get("old_string", "")), _unwrap_arg(item.get("new_string", ""))))
    elif tool_name == "replace_file_content":
        chunks.append(
            (_unwrap_arg(args.get("TargetContent", "")), _unwrap_arg(args.get("ReplacementContent", "")))
        )
    elif tool_name == "multi_replace_file_content" and isinstance(args.get("ReplacementChunks"), list):
        for item in args["ReplacementChunks"]:
            if isinstance(item, dict):
                chunks.append(
                    (
                        _unwrap_arg(item.get("TargetContent", "")),
                        _unwrap_arg(item.get("ReplacementContent", "")),
                    )
                )
    elif tool_name in ("write_file", "write_to_file", "Write"):
        if tool_name == "write_file":
            content = _unwrap_arg(args.get("Content", ""))
        elif tool_name == "write_to_file":
            content = _unwrap_arg(args.get("CodeContent", ""))
        else:
            content = _unwrap_arg(args.get("content", ""))

        new_count = _count_skips(content)
        if new_count == 0:
            return None
        if args.get("Append") is True:
            return f"Adding {new_count} test-skip/ignore marker(s) via append to `{raw_path}` requires human approval."
        existing = _read_existing_within_workspace(raw_path, ws_root)
        old_count = _count_skips(existing) if existing is not None else 0
        if new_count > old_count:
            return f"Adding test-skip/ignore marker(s) in `{raw_path}` requires human approval."
        return None

    if not chunks:
        return None
    total_old = 0
    total_new = 0
    chunk_increased = False
    for old_txt, new_txt in chunks:
        c_old = _count_skips(old_txt)
        c_new = _count_skips(new_txt)
        total_old += c_old
        total_new += c_new
        if c_new > c_old:
            chunk_increased = True
    if total_new > total_old or chunk_increased:
        return f"Adding test-skip/ignore marker(s) in `{raw_path}` requires human approval."
    return None


def main() -> None:
    if sys.stdin.isatty():
        print("{}")
        sys.exit(0)
    try:
        raw_in = sys.stdin.read().strip()
    except Exception:
        print("{}")
        sys.exit(0)
    if not raw_in:
        print("{}")
        sys.exit(0)
    try:
        payload = json.loads(raw_in)
    except Exception:
        print("{}")
        sys.exit(0)
    if not isinstance(payload, dict):
        print("{}")
        sys.exit(0)

    is_claude = any(k in payload for k in ("hook_event_name", "tool_name", "tool_input"))
    if is_claude:
        tool_name = payload.get("tool_name") if isinstance(payload.get("tool_name"), str) else ""
        tool_args = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    else:
        tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        tool_name = tc.get("name") if isinstance(tc.get("name"), str) else ""
        tool_args = tc.get("args") if isinstance(tc.get("args"), dict) else {}

    if (not is_claude and tool_name == "run_command") or (is_claude and tool_name == "Bash"):
        cmd = _unwrap_arg(tool_args.get("CommandLine", tool_args.get("command", "")))
        reason = _check_shell_command(cmd)
        if reason:
            _deny(is_claude, reason)
        _neutral(is_claude)

    if (not is_claude and tool_name in AGY_EDIT_TOOLS) or (is_claude and tool_name in CLAUDE_EDIT_TOOLS):
        ws_root = _resolve_workspace_root(payload)
        reason = _check_test_edit(tool_name, tool_args, ws_root)
        if reason:
            _ask(is_claude, reason)
        _neutral(is_claude)

    _neutral(is_claude)


if __name__ == "__main__":
    main()
