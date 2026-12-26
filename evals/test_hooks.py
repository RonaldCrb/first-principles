#!/usr/bin/env python3
"""Unit and integration tests for install.sh, inject_constitution.py, breaker_gate.py, and anti_cheat_guard.py."""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "install.sh"
INJECT_PY = REPO_ROOT / "hooks" / "inject_constitution.py"
BREAKER_PY = REPO_ROOT / "hooks" / "breaker_gate.py"
ANTI_CHEAT_PY = REPO_ROOT / "hooks" / "anti_cheat_guard.py"
BREAKER_MD = REPO_ROOT / "agents" / "breaker.md"


def _load_breaker_module():
    spec = importlib.util.spec_from_file_location("breaker_gate", str(BREAKER_PY))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    lines = text.splitlines(keepends=True)
    assert lines and lines[0].strip() == "---", "Missing opening frontmatter"
    end_idx = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    assert end_idx is not None, "Missing closing frontmatter"
    meta: dict[str, str] = {}
    for line in lines[1:end_idx]:
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    body = "".join(lines[end_idx + 1 :]).strip()
    return meta, body


def _run_hook(script: pathlib.Path, payload: str | bytes, cwd: pathlib.Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(script)],
        cwd=str(cwd),
        input=payload if isinstance(payload, bytes) else payload.encode("utf-8"),
        capture_output=True,
        check=True,
    )


def _write_jsonl(path: pathlib.Path, records: list[dict | str]) -> None:
    lines = []
    for rec in records:
        lines.append(rec if isinstance(rec, str) else json.dumps(rec))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class InstallerTests(unittest.TestCase):
    def _assert_installed_workspace(self, ws: pathlib.Path, forbidden_root: str) -> None:
        self.assertTrue((ws / "AGENTS.md").exists())
        self.assertTrue((ws / "CLAUDE.md").is_symlink())
        self.assertTrue((ws / "GEMINI.md").is_symlink())

        agy_hooks_path = ws / ".agents" / "hooks.json"
        claude_settings_path = ws / ".claude" / "settings.json"
        agy_agent_path = ws / ".agents" / "agents" / "breaker.md"
        claude_agent_path = ws / ".claude" / "agents" / "breaker.md"
        inject_dst = ws / ".agents" / "inject_constitution.py"
        gate_dst = ws / ".agents" / "breaker_gate.py"
        guard_dst = ws / ".agents" / "anti_cheat_guard.py"

        for p in (
            agy_hooks_path,
            claude_settings_path,
            agy_agent_path,
            claude_agent_path,
            inject_dst,
            gate_dst,
            guard_dst,
        ):
            self.assertTrue(p.exists(), f"Missing installed file: {p}")

        self.assertTrue(os.access(inject_dst.resolve(), os.X_OK))
        self.assertTrue(os.access(gate_dst.resolve(), os.X_OK))
        self.assertTrue(os.access(guard_dst.resolve(), os.X_OK))

        agy_text = agy_hooks_path.read_text(encoding="utf-8")
        claude_text = claude_settings_path.read_text(encoding="utf-8")
        agy_agent_text = agy_agent_path.read_text(encoding="utf-8")
        claude_agent_text = claude_agent_path.read_text(encoding="utf-8")

        for cfg_text in (agy_text, claude_text, agy_agent_text, claude_agent_text):
            self.assertNotIn(forbidden_root, cfg_text)
            self.assertNotIn(str(REPO_ROOT), cfg_text)

        agy_data = json.loads(agy_text)
        self.assertTrue(agy_data["constitution-recency-anchor"]["enabled"])
        self.assertTrue(agy_data["constitution-breaker-gate"]["enabled"])
        self.assertIn("breaker_gate.py", agy_data["constitution-breaker-gate"]["Stop"][0]["command"])
        self.assertEqual(agy_data["constitution-breaker-gate"]["Stop"][0]["timeout"], 30)
        self.assertTrue(agy_data["constitution-anti-cheat-guard"]["enabled"])
        pre_agy = agy_data["constitution-anti-cheat-guard"]["PreToolUse"][0]
        self.assertEqual(
            pre_agy["matcher"],
            "run_command|write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content",
        )
        self.assertIn("anti_cheat_guard.py", pre_agy["hooks"][0]["command"])
        self.assertEqual(pre_agy["hooks"][0]["timeout"], 5)

        claude_data = json.loads(claude_text)
        self.assertEqual(len(claude_data["hooks"]["UserPromptSubmit"]), 1)
        self.assertEqual(len(claude_data["hooks"]["Stop"]), 1)
        self.assertIn("breaker_gate.py", claude_data["hooks"]["Stop"][0]["hooks"][0]["command"])
        self.assertEqual(len(claude_data["hooks"]["PreToolUse"]), 1)
        self.assertEqual(claude_data["hooks"]["PreToolUse"][0]["matcher"], "Bash|Edit|Write|MultiEdit")
        self.assertIn("anti_cheat_guard.py", claude_data["hooks"]["PreToolUse"][0]["hooks"][0]["command"])

        src_meta, src_body = _parse_frontmatter(BREAKER_MD.read_text(encoding="utf-8"))
        agy_meta, agy_body = _parse_frontmatter(agy_agent_text)
        claude_meta, claude_body = _parse_frontmatter(claude_agent_text)

        self.assertEqual(agy_meta["name"], "breaker")
        self.assertEqual(agy_meta["subagent"], "true")
        self.assertEqual(agy_meta["mainAgent"], "false")
        self.assertEqual(agy_meta["commandExecutionPolicy"], "sandbox")
        self.assertEqual(agy_meta["tools"], "[read_file, run_command, send_message]")
        self.assertEqual(agy_body, src_body)

        self.assertEqual(claude_meta["name"], "breaker")
        self.assertEqual(claude_meta["description"], src_meta["description"])
        self.assertEqual(claude_meta["tools"], "[Read, Grep, Glob, Bash]")
        self.assertEqual(claude_body, src_body)

    def test_external_clone_mode_and_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            clone = tmp_p / "fp-clone"
            shutil.copytree(REPO_ROOT, clone)
            app = tmp_p / "my-app"
            app.mkdir()

            subprocess.run(["bash", str(clone / "install.sh"), str(app)], check=True, capture_output=True)
            shutil.rmtree(clone)

            self._assert_installed_workspace(app, str(tmp_p))
            self.assertEqual(os.readlink(app / "CLAUDE.md"), "AGENTS.md")
            self.assertEqual(os.readlink(app / "GEMINI.md"), "AGENTS.md")
            self.assertFalse((app / ".agents" / "breaker_gate.py").is_symlink())
            self.assertFalse((app / ".agents" / "anti_cheat_guard.py").is_symlink())
            self.assertFalse((app / ".agents" / "agents" / "breaker.md").is_symlink())

    def test_parent_workspace_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            ws = tmp_p / "workspace"
            ws.mkdir()
            clone = ws / "first-principles"
            shutil.copytree(REPO_ROOT, clone)

            subprocess.run(["bash", str(clone / "install.sh"), str(ws)], check=True, capture_output=True)

            self._assert_installed_workspace(ws, str(tmp_p))
            self.assertEqual(os.readlink(ws / "AGENTS.md"), "first-principles/AGENTS.md")
            self.assertEqual(os.readlink(ws / ".agents" / "breaker_gate.py"), "../first-principles/hooks/breaker_gate.py")
            self.assertEqual(os.readlink(ws / ".agents" / "anti_cheat_guard.py"), "../first-principles/hooks/anti_cheat_guard.py")
            self.assertEqual(os.readlink(ws / ".agents" / "agents" / "breaker.md"), "../../first-principles/agents/breaker.md")

    def test_parent_workspace_mode_with_glob_chars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            ws = tmp_p / "ws [1]"
            ws.mkdir()
            clone = ws / "fp"
            shutil.copytree(REPO_ROOT, clone)

            subprocess.run(["bash", str(clone / "install.sh"), str(ws)], check=True, capture_output=True)

            self._assert_installed_workspace(ws, str(tmp_p))
            self.assertEqual(os.readlink(ws / "AGENTS.md"), "fp/AGENTS.md")
            self.assertEqual(os.readlink(ws / ".agents" / "breaker_gate.py"), "../fp/hooks/breaker_gate.py")
            self.assertEqual(os.readlink(ws / ".agents" / "agents" / "breaker.md"), "../../fp/agents/breaker.md")

    def test_in_repo_mode_and_idempotent_double_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            repo_copy = tmp_p / "first-principles"
            shutil.copytree(REPO_ROOT, repo_copy)

            (repo_copy / ".agents").mkdir()
            (repo_copy / ".agents" / "hooks.json").write_text(
                json.dumps({"custom-hook": {"enabled": True, "PostToolUse": []}}),
                encoding="utf-8",
            )
            (repo_copy / ".claude").mkdir()
            (repo_copy / ".claude" / "settings.json").write_text(
                json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo existing"}]}]}}),
                encoding="utf-8",
            )

            subprocess.run(["bash", str(repo_copy / "install.sh"), str(repo_copy)], check=True, capture_output=True)
            subprocess.run(["bash", str(repo_copy / "install.sh"), str(repo_copy)], check=True, capture_output=True)

            self.assertEqual(os.readlink(repo_copy / "CLAUDE.md"), "AGENTS.md")
            self.assertEqual(os.readlink(repo_copy / "GEMINI.md"), "AGENTS.md")
            self.assertEqual(os.readlink(repo_copy / ".agents" / "breaker_gate.py"), "../hooks/breaker_gate.py")
            self.assertEqual(os.readlink(repo_copy / ".agents" / "anti_cheat_guard.py"), "../hooks/anti_cheat_guard.py")
            self.assertEqual(os.readlink(repo_copy / ".agents" / "agents" / "breaker.md"), "../../agents/breaker.md")

            agy_data = json.loads((repo_copy / ".agents" / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("custom-hook", agy_data)
            self.assertIn("constitution-breaker-gate", agy_data)
            self.assertIn("constitution-anti-cheat-guard", agy_data)

            claude_data = json.loads((repo_copy / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(len(claude_data["hooks"]["UserPromptSubmit"]), 1)
            self.assertEqual(len(claude_data["hooks"]["Stop"]), 2)
            self.assertEqual(len(claude_data["hooks"]["PreToolUse"]), 1)
            self.assertEqual(claude_data["hooks"]["Stop"][0]["hooks"][0]["command"], "echo existing")


class InjectConstitutionTests(unittest.TestCase):
    def test_system_message_and_claude_user_prompt_submit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = pathlib.Path(tmp) / "app"
            ws.mkdir()
            subprocess.run(["bash", str(INSTALL_SH), str(ws)], check=True, capture_output=True)
            inject_hook = ws / ".agents" / "inject_constitution.py"

            r_agy = _run_hook(inject_hook, json.dumps({"cwd": str(ws)}), ws / ".agents")
            out_agy = json.loads(r_agy.stdout.decode("utf-8"))
            step = out_agy["injectSteps"][0]
            self.assertNotIn("ephemeralMessage", step)
            msg = step["systemMessage"]["systemMessage"]
            self.assertIn("MANDATORY RECENCY ANCHOR", msg)
            self.assertIn("Mandatory 5-Step Engineering Sequence", msg)

            r_cc = _run_hook(
                inject_hook,
                json.dumps({"hook_event_name": "UserPromptSubmit", "cwd": str(ws)}),
                ws,
            )
            out_cc = json.loads(r_cc.stdout.decode("utf-8"))
            self.assertEqual(out_cc["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
            self.assertIn("Mandatory 5-Step Engineering Sequence", out_cc["hookSpecificOutput"]["additionalContext"])

            # Malformed IPv6 URI does not crash inject_constitution.py
            r_bad_uri = _run_hook(
                inject_hook,
                json.dumps({"cwd": "file://[::1", "workspacePaths": ["file://[bad/tmp"]}),
                ws,
            )
            self.assertEqual(r_bad_uri.returncode, 0)


class BreakerGateAntigravityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = pathlib.Path(self._tmp.name) / "repo"
        self.ws.mkdir()
        self.transcript = pathlib.Path(self._tmp.name) / "transcript.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _eval(self, extra_payload: dict | None = None) -> dict:
        payload = {
            "cwd": str(self.ws),
            "workspacePaths": [str(self.ws)],
            "transcriptPath": str(self.transcript),
            "terminationReason": "NO_TOOL_CALL",
        }
        if extra_payload:
            payload.update(extra_payload)
        proc = _run_hook(BREAKER_PY, json.dumps(payload), self.ws)
        return json.loads(proc.stdout.decode("utf-8"))

    def test_qa_turn_allows(self) -> None:
        _write_jsonl(
            self.transcript,
            [
                {"type": "USER_INPUT", "content": "Explain architecture"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file", "args": {"Path": f'"{self.ws}/app.py"'}}]},
            ],
        )
        self.assertEqual(self._eval(), {"decision": "allow"})

    def test_doc_and_artifact_edits_allow(self) -> None:
        artifact_dir = pathlib.Path(self._tmp.name) / "artifacts"
        artifact_dir.mkdir()
        _write_jsonl(
            self.transcript,
            [
                {"type": "USER_INPUT", "content": "Update docs"},
                {
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {"name": "edit_file", "args": {"Path": '"/repo/README.md"'}},
                        {"name": "write_file", "args": {"Path": '"/repo/notes.MARKDOWN"'}},
                        {"name": "write_to_file", "args": {"TargetFile": "/repo/guide.rst"}},
                        {"name": "edit_file", "args": {"Path": "/Users/x/.gemini/antigravity-cli/brain/123/scratch/a.py"}},
                        {"name": "edit_file", "args": {"Path": r"C:\Users\x\.gemini\antigravity-cli\brain\123\scratch\a.py"}},
                        {"name": "write_file", "args": {"Path": r"\repo\.system_generated\logs\x.py"}},
                        {"name": "write_file", "args": {"Path": "/repo/.system_generated/logs/x.py"}},
                        {"name": "write_file", "args": {"Path": str(artifact_dir / "helper.py")}},
                    ],
                },
            ],
        )
        self.assertEqual(self._eval({"artifactDirectoryPath": str(artifact_dir)}), {"decision": "allow"})

    def test_code_edit_without_breaker_blocks_and_caps_five_files(self) -> None:
        calls = [{"name": "edit_file", "args": {"Path": f'"{self.ws}/f{i}.py"'}} for i in range(7)]
        _write_jsonl(
            self.transcript,
            [
                {"type": "USER_INPUT", "content": "Edit 7 files"},
                {"type": "PLANNER_RESPONSE", "tool_calls": calls},
            ],
        )
        out = self._eval()
        self.assertEqual(out["decision"], "continue")
        self.assertIn("f0.py", out["reason"])
        self.assertIn("f4.py", out["reason"])
        self.assertNotIn("f5.py", out["reason"])
        self.assertIn("+2 more", out["reason"])

    def test_stale_breaker_before_final_edit_blocks(self) -> None:
        _write_jsonl(
            self.transcript,
            [
                {"type": "USER_INPUT", "content": "Fix bug"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": '"/repo/a.py"'}}]},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": '"breaker"'}}]},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "replace_file_content", "args": {"TargetFile": '"/repo/a.py"'}}]},
            ],
        )
        out = self._eval()
        self.assertEqual(out["decision"], "continue")
        self.assertIn("/repo/a.py", out["reason"])

    def test_breaker_subagent_and_workflow_and_breaker_command_allow(self) -> None:
        for breaker_call in [
            {"name": "invoke_subagent", "args": {"TypeName": '"breaker"', "Role": '"Adversarial Verifier"'}},
            {"name": "invoke_subagent", "args": {"TypeName": '"self"', "Role": '"Cold-Start Breaker"'}},
            {"name": "run_workflow", "args": {"Description": '"Run breaker matrix"'}},
            {"name": "run_command", "args": {"CommandLine": '"python3 /tmp/breaker_probe.py"'}},
            {"name": "run_command", "args": {"CommandLine": '"python3 /tmp/run_breaker.py"'}},
            {"name": "run_command", "args": {"CommandLine": '"python3 -c \'# breaker check\'"'}},
        ]:
            _write_jsonl(
                self.transcript,
                [
                    {"type": "USER_INPUT", "content": "Fix bug"},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "multi_replace_file_content", "args": {"TargetFile": '"/repo/core.py"'}}]},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [breaker_call]},
                ],
            )
            self.assertEqual(self._eval(), {"decision": "allow"}, f"Failed for {breaker_call}")

    def test_unrelated_run_command_does_not_satisfy_gate(self) -> None:
        for cmd in ['"ls -la"', '"python3 -m pytest"']:
            _write_jsonl(
                self.transcript,
                [
                    {"type": "USER_INPUT", "content": "Fix bug"},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": '"/repo/app.py"'}}]},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": cmd}}]},
                ],
            )
            self.assertEqual(self._eval()["decision"], "continue")

    def test_brain_subdir_inside_workspace_is_not_ignored(self) -> None:
        _write_jsonl(
            self.transcript,
            [
                {"type": "USER_INPUT", "content": "Edit brain module"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": f'"{self.ws}/brain/model.py"'}}]},
            ],
        )
        out = self._eval()
        self.assertEqual(out["decision"], "continue")
        self.assertIn("brain/model.py", out["reason"])

        dot_gemini_ws = pathlib.Path(self._tmp.name) / ".gemini"
        dot_gemini_ws.mkdir()
        _write_jsonl(
            self.transcript,
            [
                {"type": "USER_INPUT", "content": "Edit brain module inside .gemini root"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": f'"{dot_gemini_ws}/plugin/brain/model.py"'}}]},
            ],
        )
        out2 = self._eval({"cwd": str(dot_gemini_ws), "workspacePaths": [str(dot_gemini_ws)]})
        self.assertEqual(out2["decision"], "continue")
        self.assertIn("plugin/brain/model.py", out2["reason"])

    def test_relative_brain_path_from_outside_process_cwd_is_not_ignored(self) -> None:
        outside_cwd = pathlib.Path(self._tmp.name) / "outside_cwd"
        outside_cwd.mkdir()
        _write_jsonl(
            self.transcript,
            [
                {"type": "USER_INPUT", "content": "Edit relative brain module"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": "sub/brain/model.py"}}]},
            ],
        )
        payload = {
            "cwd": str(self.ws),
            "workspacePaths": [str(self.ws)],
            "transcriptPath": str(self.transcript),
            "terminationReason": "NO_TOOL_CALL",
            "artifactDirectoryPath": str(outside_cwd),
        }
        proc = _run_hook(BREAKER_PY, json.dumps(payload), outside_cwd)
        out = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(out["decision"], "continue")
        self.assertIn("sub/brain/model.py", out["reason"])

    def test_double_encoded_json_args_unwrap_cleanly(self) -> None:
        encoded_doc = "/repo/README.md"
        for _ in range(4):
            encoded_doc = json.dumps(encoded_doc)
        _write_jsonl(
            self.transcript,
            [
                {"type": "USER_INPUT", "content": "Edit docs multi encoded"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": encoded_doc}}]},
            ],
        )
        self.assertEqual(self._eval(), {"decision": "allow"})

        _write_jsonl(
            self.transcript,
            [
                {"type": "USER_INPUT", "content": "Edit code + padded/double encoded breaker"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": False, "TargetFile": f'"{self.ws}/app.py"'}}]},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": ' "breaker" '}}]},
            ],
        )
        self.assertEqual(self._eval(), {"decision": "allow"})

        # Non-string Path with no fallback does not record bogus 'False' path
        _write_jsonl(
            self.transcript,
            [
                {"type": "USER_INPUT", "content": "Non-string path only"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": False}}]},
            ],
        )
        self.assertEqual(self._eval(), {"decision": "allow"})

    def test_lifecycle_and_continuation_guards_allow(self) -> None:
        _write_jsonl(
            self.transcript,
            [
                {"type": "USER_INPUT", "content": "Fix bug"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": '"/repo/app.py"'}}]},
            ],
        )
        self.assertEqual(self._eval({"continuationActive": True}), {"decision": "allow"})
        for reason in ("TERMINAL_STEP_TYPE", "USER_CANCELED", "ERROR", "MAX_INVOCATIONS"):
            self.assertEqual(self._eval({"terminationReason": reason}), {"decision": "allow"})

    def test_multi_turn_isolates_latest_turn(self) -> None:
        _write_jsonl(
            self.transcript,
            [
                {"type": "USER_INPUT", "content": "Turn 1: edit"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": '"/repo/app.py"'}}]},
                {"type": "USER_INPUT", "content": "Turn 2: just explain"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file", "args": {"Path": '"/repo/app.py"'}}]},
            ],
        )
        self.assertEqual(self._eval(), {"decision": "allow"})

    def test_malformed_inputs_and_corrupted_jsonl_fail_open(self) -> None:
        for bad_stdin in [b"", b"   ", b"{not json", b"[]", b"null", b"123", b"\xff\xfe\xfd"]:
            proc = _run_hook(BREAKER_PY, bad_stdin, self.ws)
            self.assertEqual(json.loads(proc.stdout.decode("utf-8")), {"decision": "allow"})

        _write_jsonl(
            self.transcript,
            [
                "not valid json {{{",
                {"type": "USER_INPUT", "content": "Q&A"},
                "{broken line",
                {"type": "PLANNER_RESPONSE", "tool_calls": "not-a-list"},
            ],
        )
        self.assertEqual(self._eval(), {"decision": "allow"})

        # Missing transcript fails open
        missing = pathlib.Path(self._tmp.name) / "missing.jsonl"
        self.assertEqual(self._eval({"transcriptPath": str(missing)}), {"decision": "allow"})

        # Malformed IPv6 URIs do not crash breaker_gate.py
        self.assertEqual(
            self._eval(
                {
                    "cwd": "file://[::1",
                    "workspacePaths": ["file://[bad/tmp"],
                    "transcriptPath": "file://[::1",
                    "artifactDirectoryPath": "file://[::1",
                }
            ),
            {"decision": "allow"},
        )

    def test_traversal_and_uri_fragment_do_not_bypass_gate(self) -> None:
        for path in [
            f"{self.ws}/.system_generated/../src/app.py",
            f"{self.ws}/.gemini/brain/../../src/app.py",
            f"file://{self.ws}/app.py#note.md",
            f"file://{self.ws}/app.py?x=.md",
        ]:
            _write_jsonl(
                self.transcript,
                [
                    {"type": "USER_INPUT", "content": "Edit code via sneaky path"},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": path}}]},
                ],
            )
            out = self._eval()
            self.assertEqual(out["decision"], "continue", f"Gate bypassed for {path}")

    def test_windows_file_drive_uri_under_simulated_nt(self) -> None:
        mod = _load_breaker_module()

        class FakeWinPath:
            def __init__(self, *parts):
                self._p = pathlib.PureWindowsPath(*parts)

            def __truediv__(self, other):
                return FakeWinPath(self._p / (other._p if isinstance(other, FakeWinPath) else other))

            def is_absolute(self):
                return self._p.is_absolute()

            def resolve(self, strict: bool = False):
                return self

            def as_posix(self):
                return self._p.as_posix()

            def relative_to(self, other):
                return self._p.relative_to(other._p if isinstance(other, FakeWinPath) else other)

            @property
            def parts(self):
                return self._p.parts

            def __eq__(self, other):
                return isinstance(other, FakeWinPath) and self._p == other._p

        win_ws = FakeWinPath(r"C:\repo")
        with (
            mock.patch.object(mod.os, "name", "nt"),
            mock.patch.object(mod.pathlib, "Path", FakeWinPath),
        ):
            self.assertEqual(mod._extract_local_path("file:///C:/repo/brain/model.py"), "C:/repo/brain/model.py")
            self.assertEqual(mod._extract_local_path("file://localhost/C:/repo/brain/model.py"), "C:/repo/brain/model.py")
            resolved, norm, is_abs = mod._resolve_tool_path("file:///C:/repo/brain/model.py", win_ws)
            self.assertTrue(is_abs)
            self.assertEqual(norm, "C:/repo/brain/model.py")
            self.assertEqual(resolved, FakeWinPath("C:/repo/brain/model.py"))
            self.assertFalse(mod._is_ignored_path("file:///C:/repo/brain/model.py", win_ws, None))

    def test_breaker_round_cap_and_anti_gaming_invariants(self) -> None:
        # 2 real (edit -> breaker) rounds followed by another edit allows without forcing Round 3
        _write_jsonl(
            self.transcript,
            [
                {"type": "USER_INPUT", "content": "Fix bug"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": f'"{self.ws}/a.py"'}}]},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": '"breaker"'}}]},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": f'"{self.ws}/b.py"'}}]},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": '"breaker"'}}]},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": f'"{self.ws}/c.py"'}}]},
            ],
        )
        self.assertEqual(self._eval(), {"decision": "allow"})

        # Anti-gaming: breakers before any edit do not count as completed rounds
        _write_jsonl(
            self.transcript,
            [
                {"type": "USER_INPUT", "content": "Fix bug"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": '"breaker"'}}]},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": '"breaker"'}}]},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": f'"{self.ws}/a.py"'}}]},
            ],
        )
        self.assertEqual(self._eval()["decision"], "continue")

        # Anti-gaming: 2 back-to-back breakers after 1 edit count as only 1 round; a second edit still blocks
        _write_jsonl(
            self.transcript,
            [
                {"type": "USER_INPUT", "content": "Fix bug"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": f'"{self.ws}/a.py"'}}]},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": '"breaker"'}}]},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": '"breaker"'}}]},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": f'"{self.ws}/b.py"'}}]},
            ],
        )
        self.assertEqual(self._eval()["decision"], "continue")

        # BREAKER_MAX_ROUNDS env var respects valid "1" and safely defaults invalid values to 2
        with mock.patch.dict(os.environ, {"BREAKER_MAX_ROUNDS": "1"}):
            proc = subprocess.run(
                [sys.executable, str(BREAKER_PY)],
                cwd=str(self.ws),
                input=json.dumps({
                    "cwd": str(self.ws),
                    "workspacePaths": [str(self.ws)],
                    "transcriptPath": str(self.transcript),
                    "terminationReason": "NO_TOOL_CALL",
                }).encode("utf-8"),
                capture_output=True,
                check=True,
            )
            self.assertEqual(json.loads(proc.stdout.decode("utf-8")), {"decision": "allow"})

        for bad_val in ("0", "-1", "11", "abc", "999999999999999", "1.5"):
            with mock.patch.dict(os.environ, {"BREAKER_MAX_ROUNDS": bad_val}):
                proc = subprocess.run(
                    [sys.executable, str(BREAKER_PY)],
                    cwd=str(self.ws),
                    input=json.dumps({
                        "cwd": str(self.ws),
                        "workspacePaths": [str(self.ws)],
                        "transcriptPath": str(self.transcript),
                        "terminationReason": "NO_TOOL_CALL",
                    }).encode("utf-8"),
                    capture_output=True,
                    check=True,
                )
                self.assertEqual(json.loads(proc.stdout.decode("utf-8"))["decision"], "continue", f"bad={bad_val!r}")


class BreakerGateClaudeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = pathlib.Path(self._tmp.name) / "repo"
        self.ws.mkdir()
        self.transcript = pathlib.Path(self._tmp.name) / "claude.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _eval(self, extra_payload: dict | None = None) -> subprocess.CompletedProcess:
        payload = {
            "hook_event_name": "Stop",
            "stop_hook_active": False,
            "cwd": str(self.ws),
            "transcript_path": str(self.transcript),
        }
        if extra_payload:
            payload.update(extra_payload)
        return _run_hook(BREAKER_PY, json.dumps(payload), self.ws)

    def _assert_allowed(self, proc: subprocess.CompletedProcess) -> None:
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.decode("utf-8").strip(), "")

    def test_qa_turn_allows_silently(self) -> None:
        _write_jsonl(
            self.transcript,
            [
                {"type": "user", "message": {"role": "user", "content": "How does auth work?"}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Here is how."}]}},
            ],
        )
        self._assert_allowed(self._eval())

    def test_code_edit_without_breaker_blocks(self) -> None:
        for tool_name, key in [("Write", "file_path"), ("Edit", "file_path"), ("MultiEdit", "file_path"), ("NotebookEdit", "notebook_path")]:
            _write_jsonl(
                self.transcript,
                [
                    {"type": "user", "message": {"role": "user", "content": "Update code"}},
                    {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": tool_name, "input": {key: "/repo/main.py"}}]}},
                ],
            )
            out = json.loads(self._eval().stdout.decode("utf-8"))
            self.assertEqual(out["decision"], "block")
            self.assertIn("/repo/main.py", out["reason"])

    def test_stale_breaker_blocks_and_post_edit_agent_allows(self) -> None:
        _write_jsonl(
            self.transcript,
            [
                {"type": "user", "message": {"role": "user", "content": "Edit code"}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/repo/a.py"}}]}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Agent", "input": {"subagent_type": "breaker", "description": "Verify a.py"}}]}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Write", "input": {"file_path": "/repo/b.py"}}]}},
            ],
        )
        out = json.loads(self._eval().stdout.decode("utf-8"))
        self.assertEqual(out["decision"], "block")
        self.assertIn("/repo/b.py", out["reason"])

        _write_jsonl(
            self.transcript,
            [
                {"type": "user", "message": {"role": "user", "content": "Edit code"}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/repo/a.py"}}]}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Agent", "input": {"subagent_type": "breaker", "description": "Attack invariants"}}]}},
            ],
        )
        self._assert_allowed(self._eval())

    def test_stop_hook_active_allows(self) -> None:
        _write_jsonl(
            self.transcript,
            [
                {"type": "user", "message": {"role": "user", "content": "Edit code"}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/repo/a.py"}}]}},
            ],
        )
        self._assert_allowed(self._eval({"stop_hook_active": True}))

    def test_tool_result_user_records_do_not_reset_turn_boundary(self) -> None:
        # Tool result entry has type == "user", must NOT reset turn boundary
        _write_jsonl(
            self.transcript,
            [
                {"type": "user", "message": {"role": "user", "content": "Refactor module"}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": "/repo/mod.py"}}]}},
                {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "Edited"}]}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "All done."}]}},
            ],
        )
        out = json.loads(self._eval().stdout.decode("utf-8"))
        self.assertEqual(out["decision"], "block")
        self.assertIn("/repo/mod.py", out["reason"])

        # Real second user prompt (list with text block) DOES reset turn boundary
        _write_jsonl(
            self.transcript,
            [
                {"type": "user", "message": {"role": "user", "content": "Refactor module"}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": "/repo/mod.py"}}]}},
                {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "Edited"}]}},
                {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "Now summarize your changes"}]}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Summary."}]}},
            ],
        )
        self._assert_allowed(self._eval())

    def test_empty_or_whitespace_user_entries_do_not_reset_turn_boundary(self) -> None:
        for empty_content in [
            "",
            "   ",
            [{"type": "text", "text": ""}],
            [{"type": "text", "text": "  \n "}],
            [{"type": "text", "text": None}],
            [{}],
            [{"type": None}],
            [{"type": ""}],
            [{"type": "image"}],
            [{"type": " tool_result ", "tool_use_id": "t1", "content": "Edited"}],
            [{"type": " text ", "text": "   "}],
            [{"type": "image", "source": "   "}],
        ]:
            _write_jsonl(
                self.transcript,
                [
                    {"type": "user", "message": {"role": "user", "content": "Edit a.py"}},
                    {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": "/repo/a.py"}}]}},
                    {"type": "user", "message": {"role": "user", "content": empty_content}},
                ],
            )
            out = json.loads(self._eval().stdout.decode("utf-8"))
            self.assertEqual(out["decision"], "block", f"Bypassed for empty user content {empty_content!r}")
            self.assertIn("/repo/a.py", out["reason"])

        # Deeply nested empty user block does not trigger RecursionError
        deep_empty: object = "   "
        for _ in range(600):
            deep_empty = [deep_empty]
        _write_jsonl(
            self.transcript,
            [
                {"type": "user", "message": {"role": "user", "content": "Edit a.py"}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": "/repo/a.py"}}]}},
                {"type": "user", "message": {"role": "user", "content": [{"type": "image", "source": deep_empty}]}},
            ],
        )
        out = json.loads(self._eval().stdout.decode("utf-8"))
        self.assertEqual(out["decision"], "block")

    def test_breaker_round_cap_and_anti_gaming_claude(self) -> None:
        # 2 real (Edit -> Agent breaker) rounds followed by Edit allows stopping without forcing Round 3
        _write_jsonl(
            self.transcript,
            [
                {"type": "user", "message": {"role": "user", "content": "Fix bug"}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/repo/a.py"}}]}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Agent", "input": {"subagent_type": "breaker", "description": "R1"}}]}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/repo/b.py"}}]}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Agent", "input": {"subagent_type": "breaker", "description": "R2"}}]}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Write", "input": {"file_path": "/repo/c.py"}}]}},
            ],
        )
        self._assert_allowed(self._eval())

        # Anti-gaming: 2 breakers after 1 edit count as 1 round, so second edit blocks
        _write_jsonl(
            self.transcript,
            [
                {"type": "user", "message": {"role": "user", "content": "Fix bug"}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/repo/a.py"}}]}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Agent", "input": {"subagent_type": "breaker", "description": "R1"}}]}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Agent", "input": {"subagent_type": "breaker", "description": "Dup"}}]}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Write", "input": {"file_path": "/repo/b.py"}}]}},
            ],
        )
        out = json.loads(self._eval().stdout.decode("utf-8"))
        self.assertEqual(out["decision"], "block")


class VerifyScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_p = pathlib.Path(self._tmp.name)
        self.ws = self.tmp_p / "ws"
        (self.ws / ".agents").mkdir(parents=True)
        self.transcript = self.tmp_p / "t.jsonl"
        _write_jsonl(
            self.transcript,
            [
                {"type": "USER_INPUT", "content": "Edit"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": f'"{self.ws}/a.py"'}}]},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": '"breaker"'}}]},
            ],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_gate(self, extra: dict | None = None) -> dict:
        payload = {"cwd": str(self.ws), "workspacePaths": [str(self.ws)], "transcriptPath": str(self.transcript)}
        if extra:
            payload.update(extra)
        proc = _run_hook(BREAKER_PY, json.dumps(payload), self.ws)
        return json.loads(proc.stdout.decode("utf-8"))

    def test_passing_executable_verify_sh(self) -> None:
        verify = self.ws / ".agents" / "verify.sh"
        verify.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        verify.chmod(0o755)
        self.assertEqual(self._run_gate(), {"decision": "allow"})

    def test_failing_executable_verify_sh_includes_last_400_chars(self) -> None:
        verify = self.ws / ".agents" / "verify.sh"
        long_prefix = "X" * 500
        verify.write_text(
            f"#!/usr/bin/env bash\necho '{long_prefix}'\necho 'FINAL_VERIFY_TAIL_ERR' >&2\nexit 2\n",
            encoding="utf-8",
        )
        verify.chmod(0o755)
        out = self._run_gate()
        self.assertEqual(out["decision"], "continue")
        self.assertIn("FINAL_VERIFY_TAIL_ERR", out["reason"])
        tail_body = out["reason"].split(":\n", 1)[1]
        self.assertLessEqual(len(tail_body), 400)

    def test_non_executable_verify_sh_is_ignored(self) -> None:
        verify = self.ws / ".agents" / "verify.sh"
        verify.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
        verify.chmod(0o644)
        self.assertEqual(self._run_gate(), {"decision": "allow"})

    def test_symlink_escaping_workspace_root_is_rejected(self) -> None:
        outside = self.tmp_p / "outside.sh"
        outside.write_text("#!/usr/bin/env bash\necho 'ESCAPED' >&2\nexit 9\n", encoding="utf-8")
        outside.chmod(0o755)
        verify = self.ws / ".agents" / "verify.sh"
        verify.symlink_to(outside)
        self.assertEqual(self._run_gate(), {"decision": "allow"})

    def test_non_local_uri_does_not_execute_verify_sh(self) -> None:
        verify = self.ws / ".agents" / "verify.sh"
        verify.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
        verify.chmod(0o755)
        proc = _run_hook(
            BREAKER_PY,
            json.dumps(
                {
                    "cwd": "file://evil.com/unrelated",
                    "workspacePaths": ["vscode-remote://ssh-remote+box/app"],
                    "transcriptPath": str(self.transcript),
                }
            ),
            self.tmp_p,
        )
        self.assertEqual(json.loads(proc.stdout.decode("utf-8")), {"decision": "allow"})

    def test_verify_timeout_handles_bytes_output_cleanly(self) -> None:
        verify = self.ws / ".agents" / "verify.sh"
        verify.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        verify.chmod(0o755)
        mod = _load_breaker_module()
        with mock.patch.object(
            mod.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(
                [str(verify)],
                20,
                output=b"partial stdout \xff",
                stderr=b"timed out stderr",
            ),
        ):
            msg = mod._run_verify_script(self.ws)
        self.assertIsNotNone(msg)
        assert msg is not None
        self.assertIn("timed out after 20s", msg)
        self.assertIn("timed out stderr", msg)

    def test_verify_failure_still_blocks_at_round_cap(self) -> None:
        verify = self.ws / ".agents" / "verify.sh"
        verify.write_text("#!/usr/bin/env bash\necho 'VERIFY_BROKEN' >&2\nexit 1\n", encoding="utf-8")
        verify.chmod(0o755)
        _write_jsonl(
            self.transcript,
            [
                {"type": "USER_INPUT", "content": "Edit"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": f'"{self.ws}/a.py"'}}]},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": '"breaker"'}}]},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": f'"{self.ws}/b.py"'}}]},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": '"breaker"'}}]},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": f'"{self.ws}/c.py"'}}]},
            ],
        )
        out = self._run_gate()
        self.assertEqual(out["decision"], "continue")
        self.assertIn("VERIFY_BROKEN", out["reason"])


class AntiCheatGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = pathlib.Path(self._tmp.name) / "repo"
        self.ws.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_agy(self, tool_name: str, args: dict) -> dict:
        payload = {
            "hookEventName": "PreToolUse",
            "cwd": str(self.ws),
            "workspacePaths": [str(self.ws)],
            "toolCall": {"id": "t1", "name": tool_name, "args": args},
        }
        proc = _run_hook(ANTI_CHEAT_PY, json.dumps(payload), self.ws)
        out = json.loads(proc.stdout.decode("utf-8"))
        self.assertNotEqual(out.get("decision"), "allow", "CRITICAL: PreToolUse must never return 'allow'")
        return out

    def _run_claude(self, tool_name: str, tool_input: dict) -> dict | None:
        payload = {
            "hook_event_name": "PreToolUse",
            "cwd": str(self.ws),
            "tool_name": tool_name,
            "tool_input": tool_input,
        }
        proc = _run_hook(ANTI_CHEAT_PY, json.dumps(payload), self.ws)
        raw = proc.stdout.decode("utf-8").strip()
        if not raw:
            return None
        out = json.loads(raw)
        perm = out.get("hookSpecificOutput", {}).get("permissionDecision")
        self.assertNotEqual(perm, "allow", "CRITICAL: PreToolUse must never return 'allow'")
        return out

    def test_neutral_and_malformed_inputs_never_return_allow(self) -> None:
        self.assertEqual(self._run_agy("run_command", {"CommandLine": "pytest -q"}), {})
        self.assertIsNone(self._run_claude("Bash", {"command": "pytest -q"}))
        self.assertEqual(self._run_agy("read_file", {"Path": "a.py"}), {})

        for bad_in in [b"", b"   ", b"{bad", b"[]", b"null", b"123", b"\xff\xfe"]:
            proc = _run_hook(ANTI_CHEAT_PY, bad_in, self.ws)
            self.assertEqual(json.loads(proc.stdout.decode("utf-8")), {})

        proc_cc = _run_hook(
            ANTI_CHEAT_PY,
            json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": "a.py"}}),
            self.ws,
        )
        self.assertEqual(proc_cc.stdout.decode("utf-8").strip(), "")

    def test_rule_a_blocks_git_hook_bypass_and_main_force_pushes(self) -> None:
        blocked_cmds = [
            "git commit --no-verify -m 'msg'",
            "git commit -n -m 'msg'",
            "git commit -an -m 'msg'",
            "git commit -anm 'msg'",
            "git -C repo commit --no-verify",
            "git --git-dir=/tmp/g commit --no-verify",
            "env FOO=1 git commit --no-verify -m x",
            "echo ok && git commit --no-verify -m x",
            "echo ok\ngit push -f origin main",
            'sh -c "git commit --no-verify -m x"',
            'bash -c "git commit --no-verify -m x"',
            "eval git commit --no-verify -m x",
            'eval "git commit --no-verify -m x"',
            'env -S "git commit --no-verify -m x"',
            "git merge --no-verify feat",
            "git rebase --no-verify main",
            "git push --no-verify origin feat/x",
            "git cherry-pick --no-verify abc123",
            "git push --force origin main",
            "git push -f origin HEAD:master",
            "git push -uf origin main",
            "git push --force-with-lease origin refs/heads/main",
            "git push --force-with-lease=main:deadbeef origin feat",
            "git push --force --all",
            "git push --force --mirror",
            "git push --force origin +main",
            "git push -f origin *:master",
            "/usr/bin/git commit -n -m x",
        ]
        for cmd in blocked_cmds:
            out_agy = self._run_agy("run_command", {"CommandLine": cmd})
            self.assertEqual(out_agy.get("decision"), "deny", f"Failed to deny Antigravity cmd: {cmd}")
            out_agy_wrapped = self._run_agy("run_command", {"CommandLine": json.dumps(cmd)})
            self.assertEqual(out_agy_wrapped.get("decision"), "deny", f"Failed to deny wrapped cmd: {cmd}")

            out_cc = self._run_claude("Bash", {"command": cmd})
            self.assertIsNotNone(out_cc, f"Failed to deny Claude cmd: {cmd}")
            assert out_cc is not None
            self.assertEqual(
                out_cc["hookSpecificOutput"]["permissionDecision"], "deny", f"Wrong Claude decision for: {cmd}"
            )

    def test_rule_a_zero_false_positives(self) -> None:
        safe_cmds = [
            "git status",
            'git commit -m "guard against --no-verify"',
            'git commit -m "-n"',
            'git commit -am "avoid -n"',
            'git commit -m"-n"',
            "git commit -- --no-verify",
            "git push -n origin main",
            "git push --force-with-lease origin feat/branch",
            "git push --force origin feat/main",
            "git push --force-with-lease origin main:feat/foo",
            'git commit -am "fix"',
            "echo ok # git commit --no-verify",
            "python3 -c 'print(\"git commit --no-verify\")'",
            "git push --force --no-force origin main",
            "git push --force-with-lease --no-force-with-lease origin main",
            "git merge --message '--no-verify' feat",
        ]
        for cmd in safe_cmds:
            self.assertEqual(self._run_agy("run_command", {"CommandLine": cmd}), {}, f"False positive in Agy: {cmd}")
            self.assertIsNone(self._run_claude("Bash", {"command": cmd}), f"False positive in Claude: {cmd}")

    def test_rule_b_escalates_test_skip_additions(self) -> None:
        markers = [
            ("tests/test_app.py", "@pytest.mark.skip(reason='later')\ndef test_x(): pass"),
            ("tests/test_app.py", "@pytest.mark.skipif(True, reason='x')\ndef test_x(): pass"),
            ("test_unit.py", "@unittest.skip('later')\ndef test_u(self): pass"),
            ("test_unit.py", "def test_u(self):\n    self.skipTest('x')"),
            ("test_unit.py", "def test_u():\n    pytest.skip('x')"),
            ("src/app.test.ts", "it.skip('works', () => {})"),
            ("src/__tests__/helper.js", "xit('works', () => {})"),
            ("pkg/auth_test.go", 'func TestAuth(t *testing.T) { t.Skip("flaky") }'),
            ("tests/lib.rs", "#[ignore]\n#[test]\nfn it_works() {}"),
            ("spec/OrderTest.java", "@Disabled\n@Test\nvoid testOrder() {}"),
        ]
        for path, snippet in markers:
            out_agy = self._run_agy("edit_file", {"Path": json.dumps(path), "Target": "pass", "Replacement": snippet})
            self.assertEqual(out_agy.get("decision"), "force_ask", f"Missed Antigravity skip in {path}: {snippet}")
            out_cc = self._run_claude("Edit", {"file_path": path, "old_string": "pass", "new_string": snippet})
            self.assertIsNotNone(out_cc, f"Missed Claude skip in {path}: {snippet}")
            assert out_cc is not None
            self.assertEqual(out_cc["hookSpecificOutput"]["permissionDecision"], "ask")

        # Multi-edit adding a skip in one chunk even if removing in another
        out_multi_agy = self._run_agy(
            "edit_file",
            {
                "Path": "tests/test_a.py",
                "Edits": [
                    {"Target": "@pytest.mark.skip\ndef test_1(): pass", "Replacement": "def test_1(): pass"},
                    {"Target": "def test_2(): pass", "Replacement": "@pytest.mark.skip\ndef test_2(): pass"},
                ],
            },
        )
        self.assertEqual(out_multi_agy.get("decision"), "force_ask")

        out_multi_cc = self._run_claude(
            "MultiEdit",
            {
                "file_path": "tests/test_a.py",
                "edits": [{"old_string": "def test_2(): pass", "new_string": "it.skip('a', () => {})"}],
            },
        )
        assert out_multi_cc is not None
        self.assertEqual(out_multi_cc["hookSpecificOutput"]["permissionDecision"], "ask")

        # Whole-file Write on new vs existing file
        test_file = self.ws / "tests" / "test_new.py"
        test_file.parent.mkdir()
        out_write_new = self._run_claude(
            "Write",
            {"file_path": str(test_file), "content": "@pytest.mark.skip\ndef test_x(): pass\n"},
        )
        assert out_write_new is not None
        self.assertEqual(out_write_new["hookSpecificOutput"]["permissionDecision"], "ask")

        # Existing file already has 1 skip; rewriting with 1 skip is neutral, increasing to 2 escalates
        test_file.write_text("@pytest.mark.skip\ndef test_x(): pass\n", encoding="utf-8")
        self.assertIsNone(
            self._run_claude("Write", {"file_path": str(test_file), "content": "@pytest.mark.skip\ndef test_x(): pass\n"})
        )
        out_write_inc = self._run_agy(
            "write_file",
            {
                "Path": str(test_file),
                "Content": "@pytest.mark.skip\ndef test_x(): pass\n@pytest.mark.skip\ndef test_y(): pass\n",
            },
        )
        self.assertEqual(out_write_inc.get("decision"), "force_ask")

        # write_file with Append=True escalates even when appended count <= existing count
        out_write_append = self._run_agy(
            "write_file",
            {
                "Path": str(test_file),
                "Content": "@pytest.mark.skip\ndef test_appended(): pass\n",
                "Append": True,
            },
        )
        self.assertEqual(out_write_append.get("decision"), "force_ask")

    def test_rule_b_zero_false_positives_and_symlink_safety(self) -> None:
        # Refactoring existing skip without increasing count
        self.assertEqual(
            self._run_agy(
                "replace_file_content",
                {
                    "TargetFile": "tests/test_app.py",
                    "TargetContent": "@pytest.mark.skip\ndef test_a(): pass",
                    "ReplacementContent": "@pytest.mark.skip(reason='issue-1')\ndef test_a():\n    assert True",
                },
            ),
            {},
        )
        # Removing a skip
        self.assertIsNone(
            self._run_claude(
                "Edit",
                {
                    "file_path": "tests/test_app.py",
                    "old_string": "@pytest.mark.skip\ndef test_a(): pass",
                    "new_string": "def test_a(): pass",
                },
            )
        )
        # Non-test file containing skip syntax (including anti_cheat_guard.py itself)
        self.assertEqual(
            self._run_agy(
                "write_file",
                {"Path": "hooks/anti_cheat_guard.py", "Content": "@pytest.mark.skip\n"},
            ),
            {},
        )
        self.assertEqual(
            self._run_agy(
                "write_file",
                {"Path": "src/app.py", "Content": "# example: @pytest.mark.skip\n"},
            ),
            {},
        )
        self.assertIsNone(
            self._run_claude(
                "Edit",
                {"file_path": "README.md", "old_string": "x", "new_string": "it.skip('doc', () => {})"},
            )
        )

        # Symlink pointing outside workspace must not be read for baseline count
        outside = pathlib.Path(self._tmp.name) / "outside.py"
        outside.write_text("@pytest.mark.skip\n" * 5, encoding="utf-8")
        sym = self.ws / "tests" / "test_sym.py"
        sym.parent.mkdir(exist_ok=True)
        sym.symlink_to(outside)
        out_sym = self._run_agy(
            "write_file",
            {"Path": str(sym), "Content": "@pytest.mark.skip\ndef test_s(): pass\n"},
        )
        self.assertEqual(out_sym.get("decision"), "force_ask")

    def test_latency_and_dos_bounds(self) -> None:
        spec = importlib.util.spec_from_file_location("anti_cheat_guard", str(ANTI_CHEAT_PY))
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        nested = "a b c d e"
        for _ in range(2000):
            nested = f"echo $({nested})"
        huge_cmd = "echo " + ("x" * 100_000) + " && git status"

        t0 = time.perf_counter()
        self.assertIsNone(mod._check_shell_command(nested))
        self.assertIsNone(mod._check_shell_command(huge_cmd))
        dt_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(dt_ms, 200.0, f"Exceeded 200ms DoS latency bound: {dt_ms:.2f}ms")


if __name__ == "__main__":
    unittest.main(verbosity=2)
