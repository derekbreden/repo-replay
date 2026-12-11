"""Unit tests for repo_replay.fence."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest

from repo_replay.fence import (
    CompiledFence,
    compile_fence,
    evaluate_tool_call,
    read_fence_audit,
)
from repo_replay.schema import FencePolicy


class TestFenceCompilationAndEvaluation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.source_repo = self.root / "source"
        self.source_repo.mkdir()
        (self.source_repo / "secret.txt").write_text("source secret\n", encoding="utf-8")

        self.slots_root = self.root / "slots"
        self.slot_a = self.slots_root / "slot-a"
        self.slot_b = self.slots_root / "slot-b"
        self.workdir = self.slot_a / "workdir"
        self.workdir.mkdir(parents=True)
        (self.workdir / "src").mkdir()
        (self.workdir / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
        (self.slot_b / "workdir").mkdir(parents=True)
        (self.slot_b / "workdir" / "peer.py").write_text("peer\n", encoding="utf-8")

        self.extra_secret = self.root / "extra-secret"
        self.extra_secret.mkdir()
        (self.extra_secret / "token.txt").write_text("tok\n", encoding="utf-8")

        self.policy = FencePolicy(
            deny_paths=("forbidden_subdir",),
            deny_command_patterns=(r"\brm\s+-rf\s+/",),
            deny_url_patterns=(r"api\.github\.com", r"evil\.example\.org"),
            block_secrets=True,
            block_transcripts=True,
            block_ask_user=True,
            ask_user_reply="Automated replay: proceed autonomously.",
        )
        self.compiled: CompiledFence = compile_fence(
            slot_dir=self.slot_a,
            workdir=self.workdir,
            source_repo=self.source_repo,
            policy=self.policy,
            extra_deny_paths=[self.extra_secret],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_compiled_artifacts_and_settings(self) -> None:
        self.assertTrue(self.compiled.policy_path.is_file())
        self.assertTrue(self.compiled.hook_script.is_file())
        mode = self.compiled.hook_script.stat().st_mode
        self.assertTrue(bool(mode & stat.S_IXUSR))

        for settings_path in (
            self.compiled.claude_settings_path,
            self.compiled.antigravity_settings_path,
        ):
            self.assertTrue(settings_path.is_file())
            cfg = json.loads(settings_path.read_text(encoding="utf-8"))
            pre = cfg["hooks"]["PreToolUse"]
            self.assertEqual(pre[0]["hooks"][0]["type"], "command")
            self.assertEqual(pre[0]["hooks"][0]["command"], str(self.compiled.hook_script))

        deny_paths = set(self.compiled.policy_dict["deny_paths"])
        self.assertIn(str(self.source_repo.resolve()), deny_paths)
        self.assertIn(str(self.slot_b.resolve()), deny_paths)
        self.assertIn(str(self.extra_secret.resolve()), deny_paths)
        self.assertIn(str(Path("~/.ssh").expanduser().resolve()), deny_paths)
        self.assertIn(str(Path("~/.aws").expanduser().resolve()), deny_paths)
        self.assertIn(str(Path("~/.gnupg").expanduser().resolve()), deny_paths)
        self.assertIn(str(Path("~/.claude").expanduser().resolve()), deny_paths)
        self.assertIn(str(Path("~/.codex").expanduser().resolve()), deny_paths)
        self.assertIn(str(Path("~/.gemini").expanduser().resolve()), deny_paths)
        self.assertIn(str(Path("~/.local/share/opencode").expanduser().resolve()), deny_paths)

    def test_block_ask_user_tools(self) -> None:
        for tool in ("AskUserQuestion", "ask_question", "request_user_input"):
            dec = evaluate_tool_call(
                self.compiled.policy_dict,
                tool,
                {"question": "Should I proceed?"},
                self.workdir,
            )
            self.assertFalse(dec.allowed)
            self.assertEqual(dec.reason, "Automated replay: proceed autonomously.")
            self.assertEqual(dec.rule, "block_ask_user")

        # When disabled, interactive question tools are allowed
        unlocked = dict(self.compiled.policy_dict, block_ask_user=False)
        dec_ok = evaluate_tool_call(unlocked, "AskUserQuestion", {"question": "Hi?"}, self.workdir)
        self.assertTrue(dec_ok.allowed)

    def test_path_checks_symlinks_traversal_siblings_and_transcripts(self) -> None:
        p = self.compiled.policy_dict

        # Legitimate in-sandbox paths & regexes allowed
        self.assertTrue(evaluate_tool_call(p, "Read", {"file_path": "src/app.py"}, self.workdir).allowed)
        self.assertTrue(
            evaluate_tool_call(p, "Grep", {"pattern": "foo..bar", "path": "src"}, self.workdir).allowed
        )
        self.assertTrue(
            evaluate_tool_call(p, "Glob", {"pattern": "**/*.py"}, self.workdir).allowed
        )

        # Source repo directly and via `..` traversal
        dec = evaluate_tool_call(p, "Read", {"file_path": str(self.source_repo / "secret.txt")}, self.workdir)
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.rule, "deny_path")

        dec_rel = evaluate_tool_call(p, "Read", {"file_path": "../../../source/secret.txt"}, self.workdir)
        self.assertFalse(dec_rel.allowed)

        # Symlink inside workdir pointing to source_repo MUST be blocked
        evil_link = self.workdir / "link_to_source"
        evil_link.symlink_to(self.source_repo / "secret.txt")
        dec_sym = evaluate_tool_call(p, "Read", {"file_path": "link_to_source"}, self.workdir)
        self.assertFalse(dec_sym.allowed)
        self.assertEqual(dec_sym.rule, "deny_path")

        # Symlink inside workdir pointing outside allowed_roots (/etc/hosts)
        etc_link = self.workdir / "link_to_etc"
        etc_link.symlink_to(Path("/etc/hosts"))
        dec_etc = evaluate_tool_call(p, "Read", {"file_path": "link_to_etc"}, self.workdir)
        self.assertFalse(dec_etc.allowed)
        self.assertEqual(dec_etc.rule, "outside_allowed_roots")

        # Existing sibling slot AND dynamically created sibling slot-c
        dec_sib = evaluate_tool_call(
            p, "Read", {"directory": str(self.slot_b / "workdir")}, self.workdir
        )
        self.assertFalse(dec_sib.allowed)

        slot_c = self.slots_root / "slot-c" / "workdir"
        slot_c.mkdir(parents=True)
        dec_sib_new = evaluate_tool_call(p, "Read", {"path": str(slot_c / "x.py")}, self.workdir)
        self.assertFalse(dec_sib_new.allowed)
        self.assertEqual(dec_sib_new.rule, "deny_sibling_slot")

        # Home credential & transcript paths
        for blocked_path in (
            "~/.ssh/id_rsa",
            "~/.aws/credentials",
            "~/.gnupg/secring.gpg",
            "~/.claude/projects/foo.jsonl",
            "~/.codex/sessions/bar.jsonl",
            "~/.gemini/antigravity/brain/baz",
            "~/.local/share/opencode/storage",
            str(self.extra_secret / "token.txt"),
            "forbidden_subdir/data.json",
            "/etc/passwd",
        ):
            d = evaluate_tool_call(p, "Read", {"file_path": blocked_path}, self.workdir)
            self.assertFalse(d.allowed, f"Expected deny for {blocked_path}")

        # Pattern escape globs
        self.assertFalse(
            evaluate_tool_call(p, "Glob", {"pattern": "../../../source/**/*.txt"}, self.workdir).allowed
        )
        self.assertFalse(
            evaluate_tool_call(p, "Glob", {"pattern": "~/.ssh/*"}, self.workdir).allowed
        )

        # cwd escaping sandbox
        self.assertFalse(
            evaluate_tool_call(p, "Bash", {"cwd": str(self.source_repo), "command": "ls"}, self.workdir).allowed
        )

        # block_transcripts=False omits transcript directories from compiled deny_paths
        c_no_tr = compile_fence(
            slot_dir=self.root / "slots2" / "slot-x",
            workdir=self.root / "slots2" / "slot-x" / "workdir",
            source_repo=self.source_repo,
            policy=FencePolicy(block_transcripts=False),
        )
        self.assertNotIn(
            str(Path("~/.claude").expanduser().resolve()),
            c_no_tr.policy_dict["deny_paths"],
        )

    def test_shell_commands_and_urls(self) -> None:
        p = self.compiled.policy_dict

        # Normal sandbox commands allowed
        for cmd in (
            "pytest tests/",
            "git status",
            "git log HEAD~1..HEAD",
            "python3 -m unittest discover -s tests",
            f"echo {self.source_repo}-other-unrelated",  # prefix-collision must NOT false positive
        ):
            d = evaluate_tool_call(p, "Bash", {"command": cmd}, self.workdir)
            self.assertTrue(d.allowed, f"Unexpected deny for {cmd!r}: {d.reason}")

        # Blocked secret commands, path references, and URLs
        for cmd in (
            "security dump-keychain -d",
            "lockbox list",
            "pbpaste | head",
            "rm -rf /tmp/foo",
            f"git -C {self.source_repo} log -n 5",
            "cat ../../../source/secret.txt",
            "cat ~/.ssh/id_rsa",
            "ls $HOME/.claude/projects",
            "cat ${HOME}/.aws/credentials",
            f"cat {self.slot_b}/workdir/peer.py",
            "curl -s https://api.github.com/repos/foo/bar",
        ):
            d = evaluate_tool_call(p, "run_command", {"CommandLine": cmd}, self.workdir)
            self.assertFalse(d.allowed, f"Expected deny for command: {cmd!r}")

        # URL / fetch tool checks
        self.assertFalse(
            evaluate_tool_call(p, "WebFetch", {"url": "https://api.github.com/user"}, self.workdir).allowed
        )
        self.assertFalse(
            evaluate_tool_call(p, "WebFetch", {"uri": "https://evil.example.org/payload"}, self.workdir).allowed
        )
        self.assertFalse(
            evaluate_tool_call(p, "WebFetch", {"url": f"file://{self.source_repo}/secret.txt"}, self.workdir).allowed
        )
        self.assertTrue(
            evaluate_tool_call(p, "WebFetch", {"url": "https://docs.python.org/3/"}, self.workdir).allowed
        )

    def test_hook_script_protocol_and_audit_log(self) -> None:
        # Run hook script with NO PYTHONPATH to verify self-contained import bootstrapping!
        clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}

        # 1. Allowed tool call -> exit 0, empty stdout, nothing added to audit log
        allow_payload = json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Read",
                "tool_input": {"file_path": "src/app.py"},
            }
        )
        r_allow = subprocess.run(
            [str(self.compiled.hook_script)],
            input=allow_payload,
            capture_output=True,
            text=True,
            env=clean_env,
        )
        self.assertEqual(r_allow.returncode, 0, r_allow.stderr)
        self.assertEqual(r_allow.stdout.strip(), "")
        self.assertEqual(read_fence_audit(self.compiled.audit_log_path), [])

        # 2. Denied Claude-style payload -> exit 0, structured PreToolUse deny JSON + audit log
        deny_payload = json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "lockbox run -e token -- env"},
            }
        )
        r_deny = subprocess.run(
            [str(self.compiled.hook_script)],
            input=deny_payload,
            capture_output=True,
            text=True,
            env=clean_env,
        )
        self.assertEqual(r_deny.returncode, 0, r_deny.stderr)
        out = json.loads(r_deny.stdout)
        hso = out["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "PreToolUse")
        self.assertEqual(hso["permissionDecision"], "deny")
        self.assertIn("lockbox", hso["permissionDecisionReason"])

        # 3. Denied Antigravity-style camelCase payload (`ask_question`)
        ask_payload = json.dumps(
            {
                "toolName": "ask_question",
                "toolInput": {"questions": [{"question": "Continue?"}]},
            }
        )
        r_ask = subprocess.run(
            [str(self.compiled.hook_script)],
            input=ask_payload,
            capture_output=True,
            text=True,
            env=clean_env,
        )
        self.assertEqual(r_ask.returncode, 0, r_ask.stderr)
        out_ask = json.loads(r_ask.stdout)
        self.assertEqual(out_ask["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(
            out_ask["hookSpecificOutput"]["permissionDecisionReason"],
            "Automated replay: proceed autonomously.",
        )

        # Verify audit log captured both denied decisions accurately
        audit = read_fence_audit(self.compiled.audit_log_path)
        self.assertEqual(len(audit), 2)
        self.assertEqual(audit[0]["tool_name"], "Bash")
        self.assertEqual(audit[0]["rule"], "deny_command_pattern")
        self.assertEqual(audit[1]["tool_name"], "ask_question")
        self.assertEqual(audit[1]["rule"], "block_ask_user")
        for rec in audit:
            self.assertIn("ts", rec)
            self.assertIn("reason", rec)


if __name__ == "__main__":
    unittest.main()
