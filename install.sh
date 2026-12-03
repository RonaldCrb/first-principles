#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
TARGET_WORKSPACE="${1:-$(pwd)}"
TARGET_WORKSPACE="$(cd "$TARGET_WORKSPACE" && pwd -P)"

chmod +x "$REPO_DIR/hooks/inject_constitution.py" "$REPO_DIR/hooks/breaker_gate.py" "$REPO_DIR/hooks/anti_cheat_guard.py" "$REPO_DIR/evals/run_eval.py"

mkdir -p "$TARGET_WORKSPACE/.agents/agents" "$TARGET_WORKSPACE/.claude/agents"

atomic_cp() {
  local src="$1"
  local dst="$2"
  local make_exec="${3:-0}"
  local tmp
  tmp="$(mktemp "$dst.tmp.XXXXXX")"
  cp "$src" "$tmp"
  if [ "$make_exec" = "1" ]; then
    chmod +x "$tmp"
  fi
  mv -f "$tmp" "$dst"
}

atomic_ln() {
  local target="$1"
  local linkpath="$2"
  local tmpdir
  tmpdir="$(mktemp -d "$linkpath.tmp.XXXXXX")"
  ln -s "$target" "$tmpdir/link"
  mv -f "$tmpdir/link" "$linkpath"
  rmdir "$tmpdir"
}

if [ "$TARGET_WORKSPACE" = "$REPO_DIR" ]; then
  # Installed directly inside the cloned first-principles repository
  atomic_ln "AGENTS.md" "$TARGET_WORKSPACE/CLAUDE.md"
  atomic_ln "AGENTS.md" "$TARGET_WORKSPACE/GEMINI.md"
  atomic_ln "../hooks/inject_constitution.py" "$TARGET_WORKSPACE/.agents/inject_constitution.py"
  atomic_ln "../hooks/breaker_gate.py" "$TARGET_WORKSPACE/.agents/breaker_gate.py"
  atomic_ln "../hooks/anti_cheat_guard.py" "$TARGET_WORKSPACE/.agents/anti_cheat_guard.py"
  atomic_ln "../../agents/breaker.md" "$TARGET_WORKSPACE/.agents/agents/breaker.md"
elif [[ "$REPO_DIR" == "$TARGET_WORKSPACE/"* ]]; then
  # first-principles lives as a subdirectory inside TARGET_WORKSPACE (e.g., multi-repo workspace)
  REL_REPO="${REPO_DIR#"$TARGET_WORKSPACE/"}"
  for fname in AGENTS.md CLAUDE.md GEMINI.md; do
    atomic_ln "$REL_REPO/AGENTS.md" "$TARGET_WORKSPACE/$fname"
  done
  atomic_ln "../$REL_REPO/hooks/inject_constitution.py" "$TARGET_WORKSPACE/.agents/inject_constitution.py"
  atomic_ln "../$REL_REPO/hooks/breaker_gate.py" "$TARGET_WORKSPACE/.agents/breaker_gate.py"
  atomic_ln "../$REL_REPO/hooks/anti_cheat_guard.py" "$TARGET_WORKSPACE/.agents/anti_cheat_guard.py"
  atomic_ln "../../$REL_REPO/agents/breaker.md" "$TARGET_WORKSPACE/.agents/agents/breaker.md"
else
  # Installed from an external clone (e.g., /tmp/first-principles) into a standalone project
  atomic_cp "$REPO_DIR/AGENTS.md" "$TARGET_WORKSPACE/AGENTS.md"
  atomic_cp "$REPO_DIR/FIRST_PRINCIPLES.md" "$TARGET_WORKSPACE/FIRST_PRINCIPLES.md"
  atomic_ln "AGENTS.md" "$TARGET_WORKSPACE/CLAUDE.md"
  atomic_ln "AGENTS.md" "$TARGET_WORKSPACE/GEMINI.md"
  atomic_cp "$REPO_DIR/hooks/inject_constitution.py" "$TARGET_WORKSPACE/.agents/inject_constitution.py" 1
  atomic_cp "$REPO_DIR/hooks/breaker_gate.py" "$TARGET_WORKSPACE/.agents/breaker_gate.py" 1
  atomic_cp "$REPO_DIR/hooks/anti_cheat_guard.py" "$TARGET_WORKSPACE/.agents/anti_cheat_guard.py" 1
  atomic_cp "$REPO_DIR/agents/breaker.md" "$TARGET_WORKSPACE/.agents/agents/breaker.md"
fi

# Merge Antigravity / Gemini hooks (.agents/hooks.json), Claude Code hooks (.claude/settings.json),
# and generate Claude Code breaker subagent (.claude/agents/breaker.md)
python3 - \
  "$TARGET_WORKSPACE/.agents/hooks.json" \
  "$TARGET_WORKSPACE/.claude/settings.json" \
  "$REPO_DIR/agents/breaker.md" \
  "$TARGET_WORKSPACE/.claude/agents/breaker.md" <<'PY'
import json
import os
import pathlib
import sys
import tempfile

HOOK_CMD = "[ -f .agents/inject_constitution.py ] && python3 .agents/inject_constitution.py || python3 ./inject_constitution.py"
BREAKER_CMD = "[ -f .agents/breaker_gate.py ] && python3 .agents/breaker_gate.py || python3 ./breaker_gate.py"
ANTI_CHEAT_CMD = "[ -f .agents/anti_cheat_guard.py ] && python3 .agents/anti_cheat_guard.py || python3 ./anti_cheat_guard.py"


def atomic_write(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# 1. Antigravity / Gemini (.agents/hooks.json)
agy_path = pathlib.Path(sys.argv[1])
agy_data = {}
if agy_path.exists():
    try:
        parsed = json.loads(agy_path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            agy_data = parsed
    except Exception:
        agy_data = {}

agy_data["constitution-recency-anchor"] = {
    "enabled": True,
    "PreInvocation": [
        {
            "type": "command",
            "command": HOOK_CMD,
            "timeout": 5,
        }
    ],
}
agy_data["constitution-breaker-gate"] = {
    "enabled": True,
    "Stop": [
        {
            "type": "command",
            "command": BREAKER_CMD,
            "timeout": 30,
        }
    ],
}
agy_data["constitution-anti-cheat-guard"] = {
    "enabled": True,
    "PreToolUse": [
        {
            "matcher": "run_command|write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content",
            "hooks": [
                {
                    "type": "command",
                    "command": ANTI_CHEAT_CMD,
                    "timeout": 5,
                }
            ],
        }
    ],
}
atomic_write(agy_path, json.dumps(agy_data, indent=2) + "\n")

# 2. Claude Code (.claude/settings.json)
claude_path = pathlib.Path(sys.argv[2])
claude_data = {}
if claude_path.exists():
    try:
        parsed = json.loads(claude_path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            claude_data = parsed
    except Exception:
        claude_data = {}

hooks_obj = claude_data.get("hooks")
if not isinstance(hooks_obj, dict):
    hooks_obj = {}
    claude_data["hooks"] = hooks_obj

ups_list = hooks_obj.get("UserPromptSubmit")
if not isinstance(ups_list, list):
    ups_list = []
    hooks_obj["UserPromptSubmit"] = ups_list
ups_entry = {"hooks": [{"type": "command", "command": HOOK_CMD}]}
if not any(HOOK_CMD in json.dumps(item) for item in ups_list):
    ups_list.append(ups_entry)

stop_list = hooks_obj.get("Stop")
if not isinstance(stop_list, list):
    stop_list = []
    hooks_obj["Stop"] = stop_list
stop_entry = {"hooks": [{"type": "command", "command": BREAKER_CMD}]}
if not any(BREAKER_CMD in json.dumps(item) for item in stop_list):
    stop_list.append(stop_entry)

pre_list = hooks_obj.get("PreToolUse")
if not isinstance(pre_list, list):
    pre_list = []
    hooks_obj["PreToolUse"] = pre_list
pre_entry = {
    "matcher": "Bash|Edit|Write|MultiEdit",
    "hooks": [{"type": "command", "command": ANTI_CHEAT_CMD}],
}
if not any(ANTI_CHEAT_CMD in json.dumps(item) for item in pre_list):
    pre_list.append(pre_entry)

atomic_write(claude_path, json.dumps(claude_data, indent=2) + "\n")

# 3. Claude Code subagent (.claude/agents/breaker.md)
agent_src_path = pathlib.Path(sys.argv[3])
agent_dst_path = pathlib.Path(sys.argv[4])
src_lines = agent_src_path.read_text(encoding="utf-8").splitlines(keepends=True)
if not src_lines or src_lines[0].strip() != "---":
    raise ValueError(f"Missing opening YAML frontmatter in {agent_src_path}")
end_idx = next((i for i in range(1, len(src_lines)) if src_lines[i].strip() == "---"), None)
if end_idx is None:
    raise ValueError(f"Missing closing YAML frontmatter in {agent_src_path}")
fm_lines = src_lines[1:end_idx]
body = "".join(src_lines[end_idx + 1 :]).lstrip("\r\n")
desc_line = next((ln.rstrip("\r\n") for ln in fm_lines if ln.lstrip().startswith("description:")), None)
if desc_line is None:
    raise ValueError(f"Missing description in {agent_src_path}")

claude_agent = (
    "---\n"
    "name: breaker\n"
    f"{desc_line}\n"
    "tools: [Read, Grep, Glob, Bash]\n"
    "---\n\n"
    f"{body.rstrip()}\n"
)
atomic_write(agent_dst_path, claude_agent)
PY

echo "Installed First Principles into: $TARGET_WORKSPACE"
echo "  - Rules configured: AGENTS.md, CLAUDE.md, GEMINI.md (portable relative links/files)"
echo "  - Recency hooks configured: .agents/hooks.json & .claude/settings.json -> .agents/inject_constitution.py"
echo "  - Breaker subagent & Stop gate configured: .agents/agents/breaker.md, .claude/agents/breaker.md, .agents/breaker_gate.py"
echo "  - PreToolUse anti-cheat guard configured: .agents/anti_cheat_guard.py (blocks git gate bypasses & main force-pushes; escalates test skips)"
echo "  - Optional project check: create executable .agents/verify.sh to enforce local tests on Stop"
echo "  - Next: Set your model thinking budget / effort to Medium (20%)."
