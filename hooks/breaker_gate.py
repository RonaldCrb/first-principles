#!/usr/bin/env python3
"""Portable transcript-aware Stop gate enforcing Step 5 Maker-Breaker verification."""
from __future__ import annotations

import json
import os
import pathlib
import posixpath
import re
import subprocess
import sys
import urllib.parse

URI_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]+:")
WIN_ABS_RE = re.compile(r"^(?:[a-zA-Z]:[/\\]|\\\\)")
BREAKER_CMD_RE = re.compile(r"(?:\b|[_-])breaker(?:\b|[_-])", re.IGNORECASE)
DEFAULT_MAX_BREAKER_ROUNDS = 2
MAX_ROUNDS_ENV_RE = re.compile(r"^(?:[1-9]|10)$")

AGY_EDIT_TOOLS = frozenset(
    {
        "write_file",
        "edit_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
    }
)
CLAUDE_EDIT_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
DOC_EXTENSIONS = frozenset({".md", ".markdown", ".txt", ".rst", ".adoc"})

PATH_ARG_KEYS = ("Path", "path", "TargetFile", "file_path", "target_file")
CLAUDE_PATH_KEYS = ("file_path", "notebook_path")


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


def _safe_process_cwd() -> pathlib.Path | None:
    try:
        cwd = pathlib.Path.cwd().resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return cwd.parent if cwd.name in (".agents", ".claude") else cwd


def _resolve_hook_root() -> tuple[pathlib.Path | None, bool]:
    try:
        script_path = pathlib.Path(os.path.abspath(__file__))
    except Exception:
        return None, False
    parent = script_path.parent
    if parent.name in (".agents", ".claude"):
        try:
            return parent.parent.resolve(), True
        except (OSError, RuntimeError, ValueError):
            return parent.parent, True
    if parent.name == "hooks":
        try:
            return parent.parent.resolve(), False
        except (OSError, RuntimeError, ValueError):
            return parent.parent, False
    return None, False


def _is_within(child: pathlib.Path, parent: pathlib.Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def resolve_workspace_root(payload: dict) -> pathlib.Path | None:
    hook_root, enforce_hook_boundary = _resolve_hook_root()
    explicit_scope_provided = False
    ws_roots: list[pathlib.Path] = []

    raw_ws = payload.get("workspacePaths")
    if isinstance(raw_ws, list):
        for entry in raw_ws:
            if isinstance(entry, str) and entry.strip():
                explicit_scope_provided = True
                resolved = _safe_resolve(entry, strict=True)
                if resolved is not None and resolved.is_dir() and resolved not in ws_roots:
                    ws_roots.append(resolved)

    cwd_path: pathlib.Path | None = None
    raw_cwd = payload.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        explicit_scope_provided = True
        resolved = _safe_resolve(raw_cwd, strict=True)
        if resolved is not None and resolved.is_dir():
            cwd_path = resolved

    candidates: list[pathlib.Path] = []
    if cwd_path is not None:
        for ws in ws_roots:
            if _is_within(cwd_path, ws):
                candidates.append(ws)
    for ws in ws_roots:
        if ws not in candidates:
            candidates.append(ws)
    if cwd_path is not None:
        if enforce_hook_boundary and hook_root is not None and _is_within(cwd_path, hook_root):
            if hook_root not in candidates:
                candidates.append(hook_root)
        elif cwd_path not in candidates:
            candidates.append(cwd_path)

    if not candidates and not explicit_scope_provided:
        proc_cwd = _safe_process_cwd()
        if proc_cwd is not None and proc_cwd.is_dir():
            candidates.append(proc_cwd)

    if enforce_hook_boundary and hook_root is not None:
        for cand in candidates:
            if _is_within(cand, hook_root) or cand == hook_root:
                return hook_root
        return None

    return candidates[0] if candidates else None


def _unwrap_arg(val: object) -> str:
    if not isinstance(val, str):
        return ""
    cur = val
    for _ in range(16):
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
        break
    return cur


def _resolve_tool_path(
    raw_path: str,
    workspace_root: pathlib.Path | None,
) -> tuple[pathlib.Path | None, str, bool]:
    text = _extract_local_path(raw_path)
    if text is None:
        return None, "", False
    if os.name != "nt" and (WIN_ABS_RE.match(text) or (text.startswith("\\") and "/" not in text)):
        norm_win = posixpath.normpath(text.replace("\\", "/"))
        return None, norm_win, True
    slash_text = text.replace("\\", "/") if "\\" in text else text
    norm_text = posixpath.normpath(slash_text)
    path_obj = pathlib.Path(slash_text)
    is_abs = path_obj.is_absolute()
    if not is_abs:
        if workspace_root is None:
            return None, norm_text, False
        path_obj = workspace_root / path_obj
    try:
        resolved = path_obj.resolve(strict=False)
        return resolved, resolved.as_posix(), is_abs
    except (OSError, RuntimeError, ValueError):
        try:
            abs_path = pathlib.Path(os.path.abspath(path_obj))
            return abs_path, abs_path.as_posix(), is_abs
        except Exception:
            return None, norm_text, is_abs


def _is_ignored_path(
    raw_path: str,
    workspace_root: pathlib.Path | None,
    artifact_dir: pathlib.Path | None,
) -> bool:
    resolved, norm, is_abs = _resolve_tool_path(raw_path, workspace_root)
    if not norm:
        return True
    _, ext = os.path.splitext(norm)
    if ext.lower() in DOC_EXTENSIONS:
        return True
    if "/.system_generated/" in norm:
        return True
    if "/.gemini/" in norm and "/brain/" in norm:
        if workspace_root is None or ".gemini" not in workspace_root.parts:
            return True
    if artifact_dir is not None and resolved is not None and _is_within(resolved, artifact_dir):
        return True
    if "/brain/" in norm:
        if workspace_root is None:
            return is_abs
        if resolved is None or not _is_within(resolved, workspace_root):
            return True
    return False


def _read_jsonl(raw_transcript_path: object) -> list[dict]:
    if not isinstance(raw_transcript_path, str) or not raw_transcript_path.strip():
        return []
    path = _safe_resolve(raw_transcript_path, strict=True)
    if path is None or not path.is_file():
        return []
    try:
        text = path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return []
    entries: list[dict] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except Exception:
            continue
        if isinstance(parsed, dict):
            entries.append(parsed)
    return entries


def _resolve_max_rounds() -> int:
    raw = os.environ.get("BREAKER_MAX_ROUNDS", "")
    text = raw.strip() if isinstance(raw, str) else ""
    if MAX_ROUNDS_ENV_RE.fullmatch(text):
        return int(text)
    return DEFAULT_MAX_BREAKER_ROUNDS


def _scan_antigravity_turn(
    entries: list[dict],
    workspace_root: pathlib.Path | None,
    artifact_dir: pathlib.Path | None,
) -> tuple[list[tuple[tuple[int, int], str]], tuple[int, int] | None, int]:
    last_user_idx = -1
    for idx, entry in enumerate(entries):
        if entry.get("type") == "USER_INPUT":
            last_user_idx = idx

    code_edits: list[tuple[tuple[int, int], str]] = []
    last_breaker_pos: tuple[int, int] | None = None
    pending_edit = False
    breaker_rounds = 0

    for step_pos, entry in enumerate(entries[last_user_idx + 1 :]):
        tool_calls = entry.get("tool_calls")
        if not isinstance(tool_calls, list):
            continue
        for call_pos, call in enumerate(tool_calls):
            if not isinstance(call, dict):
                continue
            pos = (step_pos, call_pos)
            name = _unwrap_arg(call.get("name")).strip()
            args = call.get("args")
            if not isinstance(args, dict):
                args = {}

            is_breaker_call = False
            if name in AGY_EDIT_TOOLS:
                raw_path = ""
                for key in PATH_ARG_KEYS:
                    if key in args and args[key] is not None:
                        cand = _unwrap_arg(args[key]).strip()
                        if cand:
                            raw_path = cand
                            break
                if raw_path and not _is_ignored_path(raw_path, workspace_root, artifact_dir):
                    code_edits.append((pos, raw_path))
                    pending_edit = True
            elif name == "invoke_subagent":
                type_name = _unwrap_arg(args.get("TypeName", "")).strip().lower()
                role = _unwrap_arg(args.get("Role", "")).strip().lower()
                if type_name == "breaker" or "breaker" in role:
                    is_breaker_call = True
            elif name == "run_workflow":
                is_breaker_call = True
            elif name == "run_command":
                cmd_line = _unwrap_arg(args.get("CommandLine", ""))
                if BREAKER_CMD_RE.search(cmd_line):
                    is_breaker_call = True

            if is_breaker_call:
                last_breaker_pos = pos
                if pending_edit:
                    breaker_rounds += 1
                    pending_edit = False

    return code_edits, last_breaker_pos, breaker_rounds


def _has_meaningful_value(val: object) -> bool:
    stack: list[object] = [val]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            if cur.strip():
                return True
        elif isinstance(cur, dict):
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
        elif cur:
            return True
    return False


def _is_claude_real_user_prompt(entry: dict) -> bool:
    if entry.get("type") != "user":
        return False
    msg = entry.get("message")
    if not isinstance(msg, dict):
        return False
    content = msg.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                raw_type = block.get("type")
                if not isinstance(raw_type, str):
                    continue
                btype = raw_type.strip()
                if not btype or btype == "tool_result":
                    continue
                if btype == "text":
                    txt = block.get("text")
                    if isinstance(txt, str) and txt.strip():
                        return True
                    continue
                if any(k != "type" and _has_meaningful_value(block.get(k)) for k in block):
                    return True
            elif isinstance(block, str) and block.strip():
                return True
    return False


def _scan_claude_turn(
    entries: list[dict],
    workspace_root: pathlib.Path | None,
    artifact_dir: pathlib.Path | None,
) -> tuple[list[tuple[tuple[int, int], str]], tuple[int, int] | None, int]:
    last_user_idx = -1
    for idx, entry in enumerate(entries):
        if _is_claude_real_user_prompt(entry):
            last_user_idx = idx

    code_edits: list[tuple[tuple[int, int], str]] = []
    last_breaker_pos: tuple[int, int] | None = None
    pending_edit = False
    breaker_rounds = 0

    for step_pos, entry in enumerate(entries[last_user_idx + 1 :]):
        if entry.get("type") != "assistant":
            continue
        msg = entry.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for call_pos, block in enumerate(content):
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            pos = (step_pos, call_pos)
            name = block.get("name")
            if not isinstance(name, str):
                continue
            tool_input = block.get("input")
            if not isinstance(tool_input, dict):
                tool_input = {}

            is_breaker_call = False
            if name in CLAUDE_EDIT_TOOLS:
                raw_path = ""
                for key in CLAUDE_PATH_KEYS:
                    val = tool_input.get(key)
                    if isinstance(val, str) and val.strip():
                        raw_path = val.strip()
                        break
                if raw_path and not _is_ignored_path(raw_path, workspace_root, artifact_dir):
                    code_edits.append((pos, raw_path))
                    pending_edit = True
            elif name in ("Agent", "Task"):
                sub_type = str(tool_input.get("subagent_type") or "").lower()
                desc = str(tool_input.get("description") or "").lower()
                if "breaker" in sub_type or "breaker" in desc:
                    is_breaker_call = True
            elif name == "Bash":
                cmd_line = str(tool_input.get("command") or "")
                if BREAKER_CMD_RE.search(cmd_line):
                    is_breaker_call = True

            if is_breaker_call:
                last_breaker_pos = pos
                if pending_edit:
                    breaker_rounds += 1
                    pending_edit = False

    return code_edits, last_breaker_pos, breaker_rounds


def _to_text(val: str | bytes | None) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return val


def _combine_output(stdout: str | bytes | None, stderr: str | bytes | None) -> str:
    parts = [p for p in (_to_text(stdout).strip(), _to_text(stderr).strip()) if p]
    return "\n".join(parts)


def _run_verify_script(workspace_root: pathlib.Path | None) -> str | None:
    if workspace_root is None:
        return None
    ws_real = _safe_resolve(str(workspace_root), strict=True)
    if ws_real is None or not ws_real.is_dir():
        return None

    candidate = ws_real / ".agents" / "verify.sh"
    try:
        if not candidate.exists():
            return None
        verify_real = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None

    if not _is_within(verify_real, ws_real) or verify_real == ws_real:
        return None
    if not verify_real.is_file() or not os.access(verify_real, os.X_OK):
        return None

    try:
        proc = subprocess.run(
            [str(verify_real)],
            cwd=str(ws_real),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
    except subprocess.TimeoutExpired as exc:
        combined = _combine_output(exc.stdout, exc.stderr)
        tail = combined[-400:] if combined else "(no output)"
        return f".agents/verify.sh timed out after 20s:\n{tail}"
    except OSError as exc:
        return f".agents/verify.sh failed to execute ({exc})"

    if proc.returncode != 0:
        combined = _combine_output(proc.stdout, proc.stderr)
        tail = combined[-400:] if combined else "(no output)"
        return f".agents/verify.sh failed (exit {proc.returncode}):\n{tail}"

    return None


def _allow(is_claude: bool) -> None:
    if not is_claude:
        print(json.dumps({"decision": "allow"}))
    sys.exit(0)


def _block(is_claude: bool, reason: str) -> None:
    decision = "block" if is_claude else "continue"
    print(json.dumps({"decision": decision, "reason": reason}))
    sys.exit(0)


def main() -> None:
    payload: dict = {}
    if not sys.stdin.isatty():
        try:
            raw_bytes = (
                sys.stdin.buffer.read()
                if hasattr(sys.stdin, "buffer")
                else sys.stdin.read().encode("utf-8", errors="replace")
            )
            raw_text = raw_bytes.decode("utf-8", errors="replace").strip()
            if raw_text:
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict):
                    payload = parsed
        except Exception:
            pass

    is_claude = any(k in payload for k in ("hook_event_name", "stop_hook_active", "transcript_path"))
    if not payload:
        _allow(is_claude)

    if is_claude:
        if payload.get("stop_hook_active"):
            _allow(is_claude)
    else:
        if payload.get("continuationActive"):
            _allow(is_claude)
        term_reason = payload.get("terminationReason")
        if isinstance(term_reason, str) and term_reason.strip() and term_reason.strip() != "NO_TOOL_CALL":
            _allow(is_claude)

    workspace_root = resolve_workspace_root(payload)
    raw_artifact_dir = payload.get("artifactDirectoryPath")
    artifact_dir = (
        _safe_resolve(raw_artifact_dir, strict=False)
        if isinstance(raw_artifact_dir, str) and raw_artifact_dir.strip()
        else None
    )

    transcript_key = "transcript_path" if is_claude else "transcriptPath"
    entries = _read_jsonl(payload.get(transcript_key))
    if not entries:
        _allow(is_claude)

    if is_claude:
        code_edits, last_breaker_pos, breaker_rounds = _scan_claude_turn(entries, workspace_root, artifact_dir)
    else:
        code_edits, last_breaker_pos, breaker_rounds = _scan_antigravity_turn(entries, workspace_root, artifact_dir)

    if not code_edits:
        _allow(is_claude)

    verify_failure = _run_verify_script(workspace_root)
    if verify_failure is not None:
        _block(is_claude, verify_failure)

    if breaker_rounds >= _resolve_max_rounds():
        _allow(is_claude)

    last_code_edit_pos = code_edits[-1][0]
    if last_breaker_pos is None or last_breaker_pos <= last_code_edit_pos:
        unique_files = list(dict.fromkeys(path for _, path in code_edits))
        shown = ", ".join(unique_files[:5])
        extra = f" (+{len(unique_files) - 5} more)" if len(unique_files) > 5 else ""
        _block(
            is_claude,
            (
                f"Step 5 Maker-Breaker gate: modified code ({shown}{extra}) without a subsequent "
                "adversarial verification pass. Run the `breaker` subagent (or an adversarial breaker "
                "check) against the latest code edits before stopping."
            ),
        )

    _allow(is_claude)


if __name__ == "__main__":
    main()
