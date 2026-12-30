#!/usr/bin/env python3
"""Offline regressions for interpreter selection and fail-closed configuration."""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import execute_cortex
from security import config_manager

ROUTER = Path(__file__).resolve().parent
PLUGIN = ROUTER.parent.parent
LAUNCHER = PLUGIN / "scripts" / "run_python.sh"


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.user = self.root / "config.yaml"
        self.policy = self.root / "policy.yaml"
        for patcher in (
            patch.object(config_manager, "DEFAULT_CONFIG_PATH", self.user),
            patch.object(config_manager, "DEFAULT_ORG_POLICY_PATH", self.policy),
            patch.dict(os.environ, {}, clear=False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("CORTEX_SKILL_CONFIG", None)
        os.environ.pop("CORTEX_SKILL_ORG_POLICY", None)

    def write(self, path, text):
        path.write_text(text, encoding="utf-8")

    def test_no_yaml_no_files_uses_defaults(self):
        with patch.object(config_manager, "HAS_YAML", False):
            config = config_manager.ConfigManager()
        self.assertEqual(config.get("security.approval_mode"), "prompt")
        self.assertEqual(set(config.get("security.allowed_envelopes")), {"RO", "RW", "RESEARCH"})

    def test_no_yaml_rejects_either_file_with_actionable_error(self):
        for path in (self.user, self.policy):
            with self.subTest(path=path):
                self.write(path, "security:\n  allowed_envelopes: [RO]\n")
                with patch.object(config_manager, "HAS_YAML", False):
                    with self.assertRaises(config_manager.ConfigValidationError) as caught:
                        config_manager.ConfigManager()
                message = str(caught.exception)
                self.assertIn(str(path), message)
                self.assertIn(sys.executable, message)
                self.assertIn("-m pip install PyYAML", message)
                path.unlink()

    def test_explicit_missing_files_are_errors(self):
        for argument, path in (("config_path", self.user), ("org_policy_path", self.policy)):
            with self.subTest(argument=argument):
                with self.assertRaisesRegex(config_manager.ConfigValidationError, "not found"):
                    config_manager.ConfigManager(**{argument: path})

    def test_env_missing_files_are_errors(self):
        for name in ("CORTEX_SKILL_CONFIG", "CORTEX_SKILL_ORG_POLICY"):
            with self.subTest(name=name), patch.dict(os.environ, {name: str(self.root / "missing")}):
                with self.assertRaisesRegex(config_manager.ConfigValidationError, "not found"):
                    config_manager.ConfigManager()

    def test_unreadable_files_are_errors(self):
        original = Path.read_text
        for denied in (self.user, self.policy):
            def read_text(path, *args, **kwargs):
                if path == denied:
                    raise PermissionError("access denied")
                return original(path, *args, **kwargs)

            with self.subTest(path=denied), patch.object(Path, "read_text", read_text):
                with self.assertRaisesRegex(config_manager.ConfigValidationError, "Cannot read"):
                    config_manager.ConfigManager()

    def test_directory_and_invalid_utf8_are_errors(self):
        self.user.mkdir()
        with self.assertRaisesRegex(config_manager.ConfigValidationError, "Cannot read"):
            config_manager.ConfigManager()
        self.user.rmdir()
        self.user.write_bytes(b"\xff")
        with self.assertRaisesRegex(config_manager.ConfigValidationError, "Cannot read"):
            config_manager.ConfigManager()

    @unittest.skipIf(os.name == "nt", "Creating symlinks can require Windows administrator rights")
    def test_dangling_policy_is_not_absent(self):
        self.policy.symlink_to(self.root / "missing")
        with self.assertRaisesRegex(config_manager.ConfigValidationError, "not found"):
            config_manager.ConfigManager()

    @unittest.skipUnless(config_manager.HAS_YAML, "PyYAML-dependent parsing")
    def test_invalid_documents_rejected_before_floor_or_merge(self):
        documents = (
            "", "null", "false", "[]", "42", "security: [", "security: null",
            "security: []", "security:\n  allowed_envelopes: RO",
            "security:\n  allowed_envelopes: [typo]",
            "security:\n  allowed_envelopes: [[RO]]",
            "security:\n  approval_mode: invalid",
            "security:\n  override_user_config: 'false'",
            "security:\n  sanitize_conversation_history: 'false'",
            "security:\n  tool_prediction_confidence_threshold: true",
            "security:\n  tool_prediction_confidence_threshold: null",
            "security:\n  tool_prediction_confidence_threshold: .nan",
            "security:\n  audit_log_retention: -1",
            "security:\n  cache_dir: null",
            "security:\n  audit_log_rotation: invalid",
        )
        for path in (self.user, self.policy):
            for document in documents:
                with self.subTest(path=path, document=document):
                    self.write(path, document)
                    with self.assertRaises(config_manager.ConfigValidationError) as caught:
                        config_manager.ConfigManager()
                    self.assertIn(str(path), str(caught.exception))
            path.unlink()

    @unittest.skipUnless(config_manager.HAS_YAML, "PyYAML-dependent parsing")
    def test_precedence_and_override_preserved(self):
        self.write(self.user, "security:\n  allowed_envelopes: [RO, RW]\n  max_history_items: 1\n")
        self.write(self.policy, "security:\n  allowed_envelopes: [RO]\n  approval_mode: envelope_only\n")
        config = config_manager.ConfigManager()
        self.assertEqual(config.get("security.allowed_envelopes"), ["RO"])
        self.assertEqual(config.get("security.approval_mode"), "envelope_only")
        self.assertEqual(config.get("security.max_history_items"), 1)
        self.write(self.policy, "security:\n  override_user_config: true\n  allowed_envelopes: [RO]\n")
        self.assertEqual(config_manager.ConfigManager().get("security.max_history_items"), 3)

    @unittest.skipUnless(config_manager.HAS_YAML, "PyYAML-dependent parsing")
    def test_empty_allowlist_denies_execution(self):
        self.write(self.policy, "security:\n  allowed_envelopes: []\n")
        self.assertIsNotNone(execute_cortex._check_envelope_allowed("RO"))

    def test_validation_error_blocks_both_execution_paths_before_subprocess(self):
        self.write(self.policy, "security:\n  allowed_envelopes: [RO]\n")
        with patch.object(config_manager, "HAS_YAML", False), \
             patch.object(execute_cortex.subprocess, "Popen") as popen, \
             patch.object(execute_cortex.subprocess, "run") as run:
            result = execute_cortex.execute_cortex_streaming("show tables", envelope="RO")
            self.assertIn("PyYAML", result["error"])
            output = io.StringIO()
            args = argparse.Namespace(prompt="show tables", envelope="RO")
            with contextlib.redirect_stdout(output):
                status = execute_cortex._run_codex_mode(args)
            self.assertEqual(status, 1)
            self.assertIn("PyYAML", json.loads(output.getvalue())["error"])
            popen.assert_not_called()
            run.assert_not_called()

    def test_envelope_check_does_not_swallow_config_errors(self):
        with patch.object(config_manager, "ConfigManager", side_effect=RuntimeError("broken loader")):
            self.assertIn("execution stopped", execute_cortex._check_envelope_allowed("RO"))

    @unittest.skipUnless(config_manager.HAS_YAML, "PyYAML-dependent parsing")
    def test_invalid_policy_blocks_both_paths_before_subprocess(self):
        for policy in ("security: [", "security:\n  allowed_envelopes: RO",
                       "security:\n  allowed_envelopes: []"):
            with self.subTest(policy=policy), \
                 patch.object(execute_cortex.subprocess, "Popen") as popen, \
                 patch.object(execute_cortex.subprocess, "run") as run:
                self.write(self.policy, policy)
                result = execute_cortex.execute_cortex_streaming("show tables", envelope="RO")
                self.assertTrue(result["error"])
                with contextlib.redirect_stdout(io.StringIO()):
                    status = execute_cortex._run_codex_mode(
                        argparse.Namespace(prompt="show tables", envelope="RO")
                    )
                self.assertEqual(status, 1)
                popen.assert_not_called()
                run.assert_not_called()

    @unittest.skipUnless(config_manager.HAS_YAML, "PyYAML-dependent parsing")
    def test_valid_ro_policy_loads_in_both_execution_paths(self):
        self.write(self.policy, "security:\n  allowed_envelopes: [RO]\n")
        with patch.object(execute_cortex, "check_mcp_conflict", return_value=None), \
             patch.object(execute_cortex, "check_cortex_cli", return_value=True), \
             patch.object(execute_cortex, "_get_audit_logger", return_value=None), \
             patch.object(execute_cortex.subprocess, "Popen", side_effect=OSError("test stop")) as popen:
            execute_cortex.execute_cortex_streaming("show tables", envelope="RO")
            popen.assert_called_once()
        args = argparse.Namespace(prompt="show tables", envelope="RO", connection=None,
                                  resume_session_id=None, resume_last=False)
        completed = subprocess.CompletedProcess([], 0, b'{"type":"result","result":"ok"}\n', b"")
        with patch.object(execute_cortex, "run_cli", return_value=completed) as run, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(execute_cortex._run_codex_mode(args), 0)
            run.assert_called_once()

    def test_cache_and_audit_helpers_propagate_config_errors(self):
        import predict_tools
        import route_request
        self.write(self.policy, "security: {}")
        with patch.object(config_manager, "HAS_YAML", False):
            for helper in (execute_cortex._get_audit_logger, predict_tools.load_capabilities,
                           route_request.load_cortex_capabilities):
                with self.subTest(helper=helper.__name__):
                    with self.assertRaises(config_manager.ConfigValidationError):
                        helper()

    def test_cli_errors_are_actionable_without_tracebacks(self):
        self.write(self.policy, "security:\n  allowed_envelopes: [RO]\n")
        environment = os.environ.copy()
        environment["CORTEX_SKILL_ORG_POLICY"] = str(self.policy)
        environment["HOME"] = str(self.root)
        environment["USERPROFILE"] = str(self.root)
        # Even a regression must not launch a real CLI or touch Snowflake.
        environment["PATH"] = str(self.root / "no-cli")
        commands = (
            ("execute_cortex.py", ["--prompt", "show tables"], 1),
            ("execute_cortex.py", ["--prompt", "show tables", "--codex"], 1),
            ("route_request.py", ["--prompt", "show tables"], 1),
            ("predict_tools.py", ["--prompt", "show tables"], 1),
            ("discover_cortex.py", ["--cache-dir", str(self.root / "cache")], 1),
            ("prompt_filter.py", [], 2),
        )
        for script, arguments, expected_status in commands:
            with self.subTest(script=script, arguments=arguments):
                # -S isolates site packages so this tests actual import failure, not a mock.
                result = subprocess.run(
                    [sys.executable, "-S", str(ROUTER / script), *arguments],
                    input=json.dumps({"prompt": "show snowflake tables"}),
                    capture_output=True, text=True, env=environment, timeout=10,
                )
                self.assertEqual(result.returncode, expected_status, result.stderr)
                self.assertIn("PyYAML", result.stdout + result.stderr)
                self.assertNotIn("Traceback", result.stdout + result.stderr)

    def install_cortex(self):
        """Create a home, a CLI file and one bundled skill for session() to use."""
        self.home, self.share, self.cache = (self.root / name for name in ("home", "share", "cache"))
        self.cli = self.root / "cortex"
        self.write(self.cli, "v1")
        self.add_skill(self.share / "1" / "bundled_skills" / "demo")
        os.environ.update(HOME=str(self.home), USERPROFILE=str(self.home))
        for name in ("CORTEX_PLUGIN_BACKEND", "SNOWFLAKE_HOME"):
            os.environ.pop(name, None)
        platform.system()  # On Windows the first call may run `ver`. Don't count it.

    def add_skill(self, folder):
        folder.mkdir(parents=True)
        self.write(folder / "SKILL.md",
                   "---\nname: demo\ndescription: demo skill\n---\nUse when: stale tables\n\n")
        return folder

    def session(self, which="cortex", project="one", status=0, on_launch=lambda: None):
        """Run the hook; return its stdout and the number of CLI launches."""
        import discover_cortex
        output = io.StringIO()

        def launch(*args, **kwargs):
            on_launch()
            return subprocess.CompletedProcess([], status, f" - demo: {self.root / 'demo'}\n", "")

        with patch.object(discover_cortex.shutil, "which", return_value=which and str(self.root / which)), \
             patch.object(discover_cortex, "run_cli", side_effect=launch) as run, \
             patch.object(discover_cortex, "get_cortex_share_dir", return_value=self.share), \
             patch.object(discover_cortex.os, "getcwd", return_value=str(self.root / project)), \
             patch.object(sys, "argv", ["discover_cortex.py", "--cache-dir", str(self.cache)]), \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(discover_cortex.main(), 0)
        return output.getvalue(), run.call_count

    def assert_rediscovers_once(self):
        self.assertEqual(self.session()[1], 2, "the change must trigger discovery")
        self.assertEqual(self.session()[1], 0, "nothing changed since")

    def rewrite(self, path, old="", new="", when=1_000_000_000):
        """Write a file again, with a chosen modification time and maybe an edit."""
        self.write(path, path.read_text(encoding="utf-8").replace(old, new))
        os.utime(path, (when, when))

    def test_session_start_reuses_discovery_until_its_inputs_change(self):
        """Regression for issue #68: the hook wrote its cache but never read it."""
        import route_request
        from security.cache_manager import CacheManager
        start, day = 1_000_000, 86400
        clock_patch = patch("security.cache_manager.time.time", return_value=start)
        clock = clock_patch.start()
        self.addCleanup(clock_patch.stop)
        self.install_cortex()
        cli, share, cache, session = self.cli, self.share, self.cache, self.session
        cache_file = cache / "cortex-capabilities.json"

        cold, launches = session()
        self.assertEqual(launches, 2)
        self.assertIn("1 skills: demo", json.loads(cold)["hookSpecificOutput"]["additionalContext"])
        entry = cache_file.read_bytes()

        self.assertEqual(session(), (cold, 0))
        self.assertEqual(cache_file.read_bytes(), entry, "a hit must not extend the TTL")
        self.assertEqual(session(which=None), ("", 0), "a removed CLI must not look available")

        # An invalid policy still stops the hook when the cache is warm.
        self.write(self.policy, "security: {}")
        with patch.object(config_manager, "HAS_YAML", False), \
             self.assertRaises(config_manager.ConfigValidationError):
            session()
        self.policy.unlink()

        # Sessions reuse discovery for 24 hours. Routing can read it for 48, so a
        # session that starts late in the window keeps its skills.
        def route():
            skills = CacheManager(cache).read("cortex-capabilities") or {}
            return route_request.decide_route("show me my stale tables", skills)[0]

        clock.return_value = start + day - 60
        self.assertEqual(session(), (cold, 0))
        clock.return_value = start + day
        self.assertEqual(route(), "cortex")
        self.assertEqual(session(status=1), ("", 1), "a 24-hour-old entry must be refreshed")
        self.assertEqual(cache_file.read_bytes(), entry, "a failed refresh must keep the entry")
        for age in (day + 60, 2 * day - 1):
            clock.return_value = start + age
            self.assertEqual(route(), "cortex")
        clock.return_value = start + 2 * day
        self.assertEqual(route(), "claude")
        self.assertFalse(cache_file.exists())
        self.assertEqual(session(), (cold, 2))
        self.assertEqual(session(project="two/../one"), (cold, 0), "same directory, other spelling")

        def upgrade_cli():
            self.write(cli, "version 2")

        def add_version():
            (share / "2").mkdir()

        def expire():
            stale = json.loads(cache_file.read_text(encoding="utf-8"))
            self.write(cache_file, json.dumps({**stale, "expires_at": 0}))

        def roll_back_clock():  # Time left now exceeds what a new entry gets.
            clock.return_value -= 1

        def drop_context():  # Entry written by 3.7.2 or earlier.
            old = json.loads(cache_file.read_text(encoding="utf-8"))
            old.pop("context")
            self.write(cache_file, json.dumps(old))

        def drop_skill_folders():  # Entry that records no skill folders.
            old = json.loads(cache_file.read_text(encoding="utf-8"))
            old["context"].pop("external", None)
            self.write(cache_file, json.dumps(old))

        def garble_skill_folders():
            old = json.loads(cache_file.read_text(encoding="utf-8"))
            old["context"]["external"] = [1]
            self.write(cache_file, json.dumps(old))

        def corrupt():
            self.write(cache_file, "[]")

        def store_list():
            context = json.loads(cache_file.read_text(encoding="utf-8"))["context"]
            CacheManager(cache).write("cortex-capabilities", ["demo"], ttl=2 * day, context=context)

        for change in (upgrade_cli, add_version, expire, roll_back_clock, drop_context,
                       drop_skill_folders, garble_skill_folders, corrupt, store_list):
            with self.subTest(change=change.__name__):
                change()
                self.assertEqual(session(), (cold, 2))
                self.assertEqual(session(), (cold, 0))
        self.assertEqual(session(project="two"), (cold, 2))

        # If rediscovery fails, routing keeps the last known skills, as before.
        self.assertEqual(session(project="three", status=1), ("", 1))
        self.assertIn("demo", CacheManager(cache).read("cortex-capabilities"))

    def test_session_start_notices_skills_changed_in_default_folders(self):
        self.install_cortex()
        cortex_home, project = self.home / ".snowflake" / "cortex", self.root / "one"
        folders = [
            cortex_home, self.home / ".claude" / "skills", cortex_home / "stage_cache",
            cortex_home / "skills", cortex_home / "remote_cache", cortex_home / "plugins",
            *(project / name / "skills" for name in (".cortex", ".claude", ".agents", ".snowflake/cortex")),
            cortex_home / "stage_cache" / "stage", cortex_home / "remote_cache" / "repository",
        ]
        self.session()
        for folder in folders:
            with self.subTest(folder=folder.relative_to(self.root).as_posix()):
                self.assertEqual(self.session()[1], 0)
                self.add_skill(folder / "first")  # Also creates the folder.
                self.assert_rediscovers_once()
                second = self.add_skill(folder / "second")
                self.assert_rediscovers_once()
                self.rewrite(second / "SKILL.md")
                self.assertEqual(self.session()[1], 0, "the same content must not end reuse")
                self.rewrite(second / "SKILL.md", "stale", "fresh")  # Same size and time.
                self.assert_rediscovers_once()
                shutil.rmtree(second)
                self.assert_rediscovers_once()

        os.environ["SNOWFLAKE_HOME"] = str(self.root / "elsewhere")
        self.session()
        self.add_skill(self.root / "elsewhere" / "cortex" / "skills" / "first")
        self.assert_rediscovers_once()

    def test_session_start_notices_bundled_skill_edits(self):
        from security.cache_manager import CacheManager
        self.install_cortex()
        bundled = self.share / "1" / "bundled_skills"

        def triggers():
            return CacheManager(self.cache).read("cortex-capabilities")["demo"]["triggers"]

        self.session()
        self.assertEqual(triggers(), ["stale tables"])
        self.rewrite(bundled / "demo" / "SKILL.md")
        self.assertEqual(self.session()[1], 0, "the same content must not end reuse")
        self.rewrite(bundled / "demo" / "SKILL.md", "stale", "fresh")  # Same size and time.
        self.assert_rediscovers_once()
        self.assertEqual(triggers(), ["fresh tables"])
        self.add_skill(bundled / "added")
        self.assert_rediscovers_once()

        # A bundled edit during CLI execution forces another discovery next session.
        (self.cache / "cortex-capabilities.json").unlink()
        self.session(on_launch=lambda: self.rewrite(bundled / "demo" / "SKILL.md", "fresh", "stale"))
        self.assert_rediscovers_once()

    def test_session_start_reads_skill_folders_within_limits(self):
        self.install_cortex()
        cortex_home = self.home / ".snowflake" / "cortex"
        too_deep = [self.add_skill(cortex_home / folder / "nested") / "SKILL.md"
                    for folder in ("stage_cache/stage/group", "skills/group", "plugins/group")]
        large = self.add_skill(cortex_home / "skills" / "large") / "SKILL.md"
        self.write(large, "x" * 1024 * 1024 + "end")
        self.session()
        for path in too_deep:
            self.rewrite(path, "stale", "fresh")
        self.rewrite(large, "end", "END")
        self.assertEqual(self.session()[1], 0)
        self.rewrite(large, "END", "longer")
        self.assert_rediscovers_once()

    def test_session_start_checks_a_limited_number_of_entries(self):
        import discover_cortex
        self.install_cortex()
        cortex_home, listdir = self.home / ".snowflake" / "cortex", os.listdir
        flat = [self.add_skill(cortex_home / "skills" / name) for name in "abcd"]
        # The stage folder and "a" are entries too, so "three" is the last one checked.
        self.add_skill(cortex_home / "stage_cache" / "a")
        staged = [self.add_skill(cortex_home / "stage_cache" / "stage" / name) for name in ("one", "three")]
        with patch.object(discover_cortex, "MAX_FOLDER_ENTRIES", 4, create=True):
            self.session()
            for folders, extra in ((flat, "e"), (staged, "two")):
                with self.subTest(folder=folders[0].parent.name):
                    folders.append(self.add_skill(folders[0].parent / extra))
                    self.assert_rediscovers_once()  # Now over the limit.
                    self.rewrite(folders[-1] / "SKILL.md", "stale", "fresh")
                    self.assertEqual(self.session()[1], 0, "past the limit")
                    with patch.object(os, "listdir", side_effect=lambda path: sorted(listdir(path), reverse=True)):
                        self.assertEqual(self.session()[1], 0, "the listing order must not matter")
                    self.rewrite(folders[-2] / "SKILL.md", "stale", "fresh")
                    self.assert_rediscovers_once()

    def test_session_start_does_not_follow_links_out_of_a_cache(self):
        self.install_cortex()
        cache = self.home / ".snowflake" / "cortex" / "stage_cache"
        self.add_skill(cache / "stage" / "first")
        outside = self.add_skill(self.root / "outside" / "Documents") / "SKILL.md"
        (cache / "partial").mkdir()
        try:
            (cache / "group").symlink_to(outside.parent.parent, target_is_directory=True)
            (cache / "stage" / "skill").symlink_to(outside.parent, target_is_directory=True)
            (cache / "partial" / "SKILL.md").symlink_to(outside)
        except OSError:
            self.skipTest("Creating links needs extra rights on Windows")

        with patch.object(os, "listdir", side_effect=os.listdir) as listed, \
             patch("builtins.open", side_effect=open) as opened:
            self.session()
        used = [os.path.realpath(call.args[0]) for call in listed.call_args_list + opened.call_args_list]
        self.assertIn(os.path.realpath(cache / "stage"), used)
        self.assertEqual([path for path in used if path.startswith(os.path.realpath(self.root / "outside"))], [])
        self.assertNotIn("Documents", (self.cache / "cortex-capabilities.json").read_text(encoding="utf-8"))
        self.rewrite(outside, "stale", "fresh")
        self.assertEqual(self.session()[1], 0)
        self.add_skill(cache / "stage" / "second")
        self.assert_rediscovers_once()

        # Linking a skill into an ordinary skill folder is a normal way to install it.
        user_skills = self.home / ".claude" / "skills"
        user_skills.mkdir(parents=True)
        (user_skills / "linked").symlink_to(outside.parent, target_is_directory=True)
        self.assert_rediscovers_once()
        self.rewrite(outside, "fresh", "stale")
        self.assert_rediscovers_once()

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_session_start_does_not_open_named_pipes(self):
        self.install_cortex()
        self.write(self.cli, "#!/bin/sh\necho ' - demo: /demo'\n")
        self.cli.chmod(0o755)
        self.add_skill(self.home / ".local" / "share" / "cortex" / "1" / "bundled_skills" / "demo")
        for name in (".claude/skills/pipe/SKILL.md", ".snowflake/cortex/skills.json"):
            pipe = self.home / name
            pipe.parent.mkdir(parents=True)
            os.mkfifo(pipe)
        # Nothing writes to the pipes, so opening one blocks until the time limit fails the test.
        result = subprocess.run(
            [sys.executable, str(ROUTER / "discover_cortex.py"), "--cache-dir", str(self.cache)],
            env={**os.environ, "PATH": f"{self.root}{os.pathsep}{os.environ['PATH']}"},
            cwd=self.root, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
        )
        self.assertIn("1 skills: demo", result.stdout, result.stderr)

    def test_session_start_ends_without_skills_when_the_cli_hangs(self):
        import discover_cortex
        self.install_cortex()
        for list_hangs, reason in ((True, "Command timed out"), (False, "cannot list skills")):
            calls, waits, output, errors = [], [], io.StringIO(), io.StringIO()

            def launch(cmd, timeout, **_):
                calls.append(cmd[cmd.index(str(self.cli)) + 1:])  # Drop the Windows cmd.exe prefix.
                if "--version" in cmd or list_hangs:
                    waits.append(timeout)
                    raise subprocess.TimeoutExpired(cmd, timeout)
                return subprocess.CompletedProcess(cmd, 1, "", reason)

            with self.subTest(list_hangs=list_hangs), \
                 patch.object(discover_cortex.shutil, "which", return_value=str(self.cli)), \
                 patch.object(discover_cortex, "run_cli", side_effect=launch), \
                 patch.object(discover_cortex, "get_cortex_share_dir", return_value=self.share), \
                 patch.object(discover_cortex.os, "getcwd", return_value=str(self.root)), \
                 patch.object(sys, "argv", ["discover_cortex.py", "--cache-dir", str(self.cache)]), \
                 contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                self.assertEqual(discover_cortex.main(), 0)
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(errors.getvalue(), "Discovering Cortex Code capabilities...\n"
                                                    f"Error running cortex skill list: {reason}\n")
                self.assertEqual(calls, [["--version"], ["skill", "list"]])
                self.assertLessEqual(sum(waits), 35)
                self.assertFalse((self.cache / "cortex-capabilities.json").exists())

    def test_session_start_survives_failure_to_read_skill_folders(self):
        self.install_cortex()

        def delete_project():
            os.getcwd.side_effect = FileNotFoundError("deleted")  # session() patches getcwd.

        self.assertEqual(self.session(status=1, on_launch=delete_project), ("", 1))
        output, launches = self.session(on_launch=delete_project)
        self.assertEqual(launches, 2)
        self.assertIn("1 skills: demo", output)
        self.assert_rediscovers_once()

    def test_session_start_ignores_cli_state_but_notices_registered_skills(self):
        self.install_cortex()
        cortex_home = self.home / ".snowflake" / "cortex"
        (cortex_home / "conversations").mkdir(parents=True)
        registry = cortex_home / "skills.json"
        self.write(registry, "{}")
        staged = self.add_skill(cortex_home / "stage_cache" / "staged") / "SKILL.md"
        self.session()

        # A routed prompt runs the CLI, which writes here. That must not end reuse.
        self.write(cortex_home / "conversations" / "new.json", "{}")
        self.write(cortex_home / "history", "show tables")
        for path in (registry, staged):
            self.rewrite(path)
        self.assertEqual(self.session()[1], 0)

        self.write(registry, '{"local": ["/team/skills"]}')
        self.assert_rediscovers_once()
        registry.unlink()
        self.assert_rediscovers_once()

        # Files the CLI writes while discovery runs must not cost the next session another run.
        runs = []

        def write_state():
            runs.append(None)
            self.write(registry, json.dumps({"runs": len(runs)}))
            self.add_skill(cortex_home / "stage_cache" / f"run{len(runs)}")

        (self.cache / "cortex-capabilities.json").unlink()
        self.assertEqual(self.session(on_launch=write_state)[1], 2)
        self.assertEqual(self.session(on_launch=write_state)[1], 0)

    def test_invalid_cache_envelope_is_a_deleted_miss(self):
        from security.cache_manager import CacheManager
        manager = CacheManager(self.root)
        manager.write("entry", {"demo": {}})
        entry = json.loads((self.root / "entry.json").read_text(encoding="utf-8"))
        # json reads NaN and Infinity as floats, and neither would ever expire.
        stamps = ("soon", None, float("nan"), float("inf"), 10 ** 400)
        for bad in ([], None, *({**entry, "expires_at": stamp} for stamp in stamps)):
            with self.subTest(bad=str(bad)[:60]):
                self.write(self.root / "entry.json", json.dumps(bad))
                self.assertIsNone(manager.read("entry"))
                self.assertFalse((self.root / "entry.json").exists())

    def test_unrelated_prompts_do_not_load_policy(self):
        import prompt_filter
        output = io.StringIO()
        with patch.object(config_manager, "ConfigManager") as loader, \
             patch.object(sys, "stdin", io.StringIO('{"prompt":"what is the weather today"}')), \
             contextlib.redirect_stdout(output):
            with self.assertRaises(SystemExit) as caught:
                prompt_filter.main()
        self.assertEqual(caught.exception.code, 0)
        self.assertEqual(json.loads(output.getvalue()), {})
        loader.assert_not_called()


class WindowsTimeoutTests(unittest.TestCase):
    """Issue #68: a time limit must hold when cmd.exe starts the CLI.

    Windows runs the real cmd.exe and taskkill. Elsewhere shell scripts stand in for them
    and subprocess.run takes its own Windows branch, so the process tree, the open pipes
    and the endless wait are still real.
    """
    LIFETIME = 15  # How long the CLI holds the pipes if nothing stops it.
    BOUND = 10  # Generous for a slow machine: the limits below are 0.5 seconds.

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.beats, self.stop = self.root / "beats", self.root / "stop"
        self.addCleanup(self.end_cli)
        child = self.root / "child.py"
        child.write_text(
            "import os, pathlib, time\n"
            "print('{\"type\": \"result\", \"result\": \"ok\"}', flush=True)\n"
            f"end = time.monotonic() + {self.LIFETIME}\n"
            f"pathlib.Path({str(self.root / 'pid')!r}).write_text(str(os.getpid()))\n"
            f"while time.monotonic() < end and not os.path.exists({str(self.stop)!r}):\n"
            f"    with open({str(self.beats)!r}, 'a') as beats:\n"
            "        beats.write('.')\n"
            "    time.sleep(0.05)\n", encoding="utf-8")
        if os.name == "nt":
            self.cli = self.root / "cortex.cmd"
            self.cli.write_text(f'@"{sys.executable}" "{child}"\n', encoding="utf-8")
        else:
            self.cli = self.root / "cortex"
            self.script("cortex", f"{shlex.quote(sys.executable)} {shlex.quote(str(child))}\nexit $?")
            self.script("cmd.exe", 'shift\n"$@"\nexit $?')
            self.script("System32/taskkill.exe",
                        f'[ "$1 $2 $3" = "/T /F /PID" ] && kill -0 "$4" || exit 128\n'
                        f'kill -9 "$4" $(cat {shlex.quote(str(self.root / "pid"))})')

    def script(self, name, body):
        path = self.root / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)

    def end_cli(self):
        self.stop.touch()
        time.sleep(0.5)

    def cli_is_running(self):
        before = self.beats.stat().st_size
        time.sleep(0.5)
        return self.beats.stat().st_size > before

    @contextlib.contextmanager
    def windows(self):
        """Use short limits that start once the CLI is up, and Windows behaviour everywhere."""
        def short(method):
            def call(process, *args, timeout=None):
                if timeout and timeout >= 5:  # The callers' limits, not the helper's own.
                    deadline = time.monotonic() + 30
                    while not self.beats.exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    timeout = 0.5
                return method(process, *args, timeout=timeout)
            return call

        popen, kill = subprocess.Popen, subprocess.Popen.kill

        def windows_kill(process):
            kill(process)
            subprocess._mswindows = True  # Makes subprocess.run wait for the pipes, as on Windows.

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(shutil, "which", return_value=str(self.cli)))
            stack.enter_context(patch.object(popen, "communicate", short(popen.communicate)))
            stack.enter_context(patch.object(popen, "wait", short(popen.wait)))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            if os.name != "nt":
                stack.enter_context(patch.dict(os.environ, {
                    "SystemRoot": str(self.root), "PATH": f"{self.root}{os.pathsep}{os.environ['PATH']}"}))
                stack.enter_context(patch.object(platform, "system", return_value="Windows"))
                stack.enter_context(patch.object(subprocess, "_mswindows", False))
                stack.enter_context(patch.object(popen, "kill", windows_kill))
            yield

    def codex_error(self):
        args = argparse.Namespace(prompt="show tables", envelope="RO", connection=None,
                                  resume_session_id=None, resume_last=False)
        with patch.object(execute_cortex, "_check_envelope_allowed", return_value=None), \
             patch.object(execute_cortex, "local_execution_error", return_value=None), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(execute_cortex._run_codex_mode(args), 1)
        text = output.getvalue()
        return json.loads(text[text.index("{"):])["error"]

    def test_a_timeout_stops_the_cli_and_keeps_what_callers_report(self):
        import discover_cortex
        for name, call, expected in (
            ("version", execute_cortex.check_cortex_cli, "^True$"),
            ("skills", lambda: discover_cortex.run_command(discover_cortex._cortex_cmd(["skill", "list"])),
             r"^\('', 'Command timed out', 1\)$"),
            ("codex", self.codex_error, "timed out after 600 seconds$"),
        ):
            with self.subTest(caller=name):
                with self.windows():
                    start = time.monotonic()
                    reported = call()
                    elapsed = time.monotonic() - start
                self.assertRegex(str(reported), expected)
                self.assertLess(elapsed, self.BOUND)
                self.assertFalse(self.cli_is_running())
            self.beats.unlink()

    def test_a_streaming_cli_that_does_not_exit_is_stopped(self):
        with patch.object(execute_cortex, "check_mcp_conflict", return_value=None), \
             patch.object(execute_cortex, "check_cortex_cli", return_value=True), \
             patch.object(execute_cortex, "_check_envelope_allowed", return_value=None), \
             patch.object(execute_cortex, "local_execution_error", return_value=None), \
             patch.object(execute_cortex, "_get_audit_logger", return_value=None), self.windows():
            start = time.monotonic()
            results = execute_cortex.execute_cortex_streaming("show tables", envelope="RO")
            elapsed = time.monotonic() - start
        self.assertEqual(results["final_result"], "ok")
        self.assertIsNone(results["error"])
        self.assertLess(elapsed, self.BOUND)
        self.assertFalse(self.cli_is_running())

    def test_posix_streaming_timeout_still_reports_nonzero_exit_error(self):
        fake_proc = unittest.mock.MagicMock()
        fake_proc.stdout = ['{"type": "result", "result": "ok"}\n']
        fake_proc.stderr = io.StringIO("cleanup failed\n")
        fake_proc.returncode = 1
        fake_proc.wait.side_effect = [subprocess.TimeoutExpired(["cortex"], 5), 1]
        with patch.object(execute_cortex, "check_mcp_conflict", return_value=None), \
             patch.object(execute_cortex, "check_cortex_cli", return_value=True), \
             patch.object(execute_cortex, "_check_envelope_allowed", return_value=None), \
             patch.object(execute_cortex, "local_execution_error", return_value=None), \
             patch.object(execute_cortex, "_get_audit_logger", return_value=None), \
             patch.object(execute_cortex.platform, "system", return_value="Darwin"), \
             patch.object(execute_cortex.subprocess, "Popen", return_value=fake_proc):
            results = execute_cortex.execute_cortex_streaming("show tables", envelope="RO")
        self.assertEqual(results["error"], "cleanup failed\n")

    def test_a_timeout_holds_when_the_tree_kill_does_not_work(self):
        failures = {"missing": None, "fails": "exit 1", "hangs": "exec sleep 30"}
        for name, body in failures.items():
            if os.name == "nt" and name != "missing":
                continue  # The real taskkill can't be replaced there.
            with self.subTest(taskkill=name), self.windows(), contextlib.ExitStack() as stack:
                if os.name == "nt":
                    stack.enter_context(patch("cli_process.stop_tree"))
                elif body:
                    self.script("System32/taskkill.exe", body)
                else:
                    (self.root / "System32" / "taskkill.exe").unlink()
                start = time.monotonic()
                self.assertTrue(execute_cortex.check_cortex_cli())
                self.assertLess(time.monotonic() - start, self.BOUND)
                self.assertTrue(self.cli_is_running(), "the CLI must still hold the pipes")
            self.end_cli()
            self.stop.unlink()
            self.beats.unlink()

    def test_a_cli_that_finishes_gives_the_same_result_as_subprocess_run(self):
        from cli_process import run_cli
        code = ("import os, sys; print(os.environ['PROBE'], sys.stdin.read()); "
                "print('problem', file=sys.stderr); sys.exit(3)")
        cmd = [sys.executable, "-c", code]
        env = {**os.environ, "PROBE": "probe"}
        for options in ({"input": b"prompt"}, {"input": "prompt", "text": True},
                        {"stdin": subprocess.DEVNULL, "text": True}):
            with self.subTest(options=options):
                expected = subprocess.run(cmd, capture_output=True, timeout=60, env=env, **options)
                self.assertEqual(expected.returncode, 3)
                for system in ("Windows", "Linux"):
                    with patch.object(platform, "system", return_value=system):
                        result = run_cli(cmd, timeout=60, env=env, **options)
                    self.assertEqual(vars(result), vars(expected))

    def test_other_systems_do_not_use_taskkill(self):
        from cli_process import run_cli, stop_tree
        with patch.object(platform, "system", return_value="Darwin"), \
             patch.object(subprocess, "Popen", side_effect=AssertionError("started a process")), \
             patch.object(subprocess, "run") as run:
            stop_tree(None)
            run.assert_not_called()
            self.assertIs(run_cli(["cortex"], timeout=5, text=True), run.return_value)
            run.assert_called_once_with(["cortex"], input=None, capture_output=True, timeout=5, text=True)


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.bash = shutil.which("bash")
        if os.name == "nt":
            git_bash = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe"
            if git_bash.exists():
                self.bash = str(git_bash)
        if not self.bash:
            self.skipTest("Bash is required for plugin hooks")
        self.directory = tempfile.TemporaryDirectory(prefix="launcher tests ")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def stub(self, name, body):
        script = self.root / name
        with script.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write("#!/bin/bash\n" + body + "\n")
        script.chmod(0o755)

    def launch(self, arguments=None, stdin=""):
        search_path = self.root.as_posix()
        if os.name == "nt":
            search_path = "/" + search_path[0].lower() + search_path[2:]
        return subprocess.run(
            [self.bash, "--noprofile", "--norc", "-c",
             'export PATH="$1"; shift; source "$@"', "test-launcher",
             search_path, LAUNCHER.as_posix(), *(arguments or [])],
            input=stdin, text=True, capture_output=True, timeout=10,
        )

    def test_python3_only_preserves_stdin_and_arguments(self):
        executable = Path(sys.executable).as_posix()
        self.stub("python3", f"exec {shlex.quote(executable)} \"$@\"")
        result = self.launch(
            ["-c", "import json,sys; print(json.dumps([sys.argv[1:], sys.stdin.read()]))",
             "value with spaces", "literal;$argument"], stdin='{"prompt":"hello"}',
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout),
                         [["value with spaces", "literal;$argument"], '{"prompt":"hello"}'])

    def test_python3_preferred_and_script_failure_never_retried(self):
        self.stub("python3", 'if [ "$1" = -c ]; then exit 0; fi\nprintf "first\\n"; exit 23')
        self.stub("python", 'printf "UNEXPECTED FALLBACK\\n"; exit 0')
        result = self.launch(["script.py"])
        self.assertEqual(result.returncode, 23)
        self.assertEqual(result.stdout, "first\n")

    def test_python_only_fallback(self):
        executable = Path(sys.executable).as_posix()
        self.stub("python", f"exec {shlex.quote(executable)} \"$@\"")
        result = self.launch(["-c", "import sys; print(sys.version_info[0])"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "3")

    def test_bad_python3_probe_uses_verified_python(self):
        self.stub("python3", "exit 1")
        executable = Path(sys.executable).as_posix()
        self.stub("python", f"exec {shlex.quote(executable)} \"$@\"")
        result = self.launch(["-c", "import sys; print(sys.version_info[0])"])
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_or_python2_interpreter_is_rejected(self):
        self.assertEqual(self.launch().returncode, 127)
        self.stub("python", 'if [ "$1" = -c ]; then exit 1; fi\nprintf "SHOULD NOT RUN\\n"')
        result = self.launch(["script.py"])
        self.assertEqual(result.returncode, 127)
        self.assertIn("requires Python 3", result.stderr)
        self.assertEqual(result.stdout, "")

    def stub_in(self, folder, name, body):
        directory = self.root / folder
        directory.mkdir(exist_ok=True)
        script = directory / name
        with script.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write("#!/bin/bash\n" + body + "\n")
        script.chmod(0o755)

    def launch_with_path(self, folders, arguments=None):
        parts = []
        for folder in folders:
            path = (self.root / folder).as_posix()
            if os.name == "nt":
                path = "/" + path[0].lower() + path[2:]
            parts.append(path)
        return subprocess.run(
            [self.bash, "--noprofile", "--norc", "-c",
             'export PATH="$1"; shift; source "$@"', "test-launcher",
             ":".join(parts), LAUNCHER.as_posix(), *(arguments or [])],
            text=True, capture_output=True, timeout=10,
        )

    def test_prefers_a_python_with_pyyaml_over_an_earlier_venv_without_it(self):
        # Issue #54: an activated venv's python3 without PyYAML must not shadow one that has it.
        # Probe exit codes: 0 = Python 3 with PyYAML, 2 = Python 3 without it.
        self.stub_in("venv", "python3", 'if [ "$1" = -c ]; then exit 2; fi\nprintf "venv\\n"')
        self.stub_in("system", "python3", 'if [ "$1" = -c ]; then exit 0; fi\nprintf "system\\n"')
        result = self.launch_with_path(["venv", "system"], ["script.py"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "system\n")

    def test_without_pyyaml_anywhere_uses_the_first_python3_as_before(self):
        # Built-in defaults need no PyYAML; the config loader still fails closed with a clear error.
        self.stub_in("venv", "python3", 'if [ "$1" = -c ]; then exit 2; fi\nprintf "venv\\n"')
        self.stub_in("system", "python3", 'if [ "$1" = -c ]; then exit 2; fi\nprintf "system\\n"')
        result = self.launch_with_path(["venv", "system"], ["script.py"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "venv\n")

    def test_hooks_and_skills_use_shared_launcher(self):
        hooks = json.loads((PLUGIN / "hooks/hooks.json").read_text())["hooks"]
        for matchers in hooks.values():
            for matcher in matchers:
                for hook in matcher["hooks"]:
                    self.assertIn("scripts/run_python.sh", hook["command"])
                    self.assertNotIn("||", hook["command"])
        for skill in ("cortex-router", "cortex-run", "cortex-setup"):
            text = (PLUGIN / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("scripts/run_python.sh", text)
            self.assertNotRegex(text, r"(?m)^python(?:3)? ")


class ValidationTests(unittest.TestCase):
    """Tests for config_manager validation rules added in this PR."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.user = self.root / "config.yaml"
        self.policy = self.root / "policy.yaml"
        for patcher in (
            patch.object(config_manager, "DEFAULT_CONFIG_PATH", self.user),
            patch.object(config_manager, "DEFAULT_ORG_POLICY_PATH", self.policy),
            patch.dict(os.environ, {}, clear=False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("CORTEX_SKILL_CONFIG", None)
        os.environ.pop("CORTEX_SKILL_ORG_POLICY", None)

    def write(self, path, text):
        path.write_text(text, encoding="utf-8")

    @unittest.skipUnless(config_manager.HAS_YAML, "PyYAML-dependent parsing")
    def test_valid_audit_log_rotation_patterns_accepted(self):
        for rotation in ("10MB", "500KB", "1GB", "100"):
            with self.subTest(rotation=rotation):
                self.write(self.user, f"security:\n  audit_log_rotation: '{rotation}'\n")
                config = config_manager.ConfigManager()
                self.assertEqual(config.get("security.audit_log_rotation"), rotation)
            self.user.unlink()

    @unittest.skipUnless(config_manager.HAS_YAML, "PyYAML-dependent parsing")
    def test_invalid_audit_log_rotation_rejected(self):
        for rotation in ("big", "10TB", "MB", "-5", "10 MB"):
            with self.subTest(rotation=rotation):
                self.write(self.user, f"security:\n  audit_log_rotation: '{rotation}'\n")
                with self.assertRaises(config_manager.ConfigValidationError):
                    config_manager.ConfigManager()
            self.user.unlink()

    @unittest.skipUnless(config_manager.HAS_YAML, "PyYAML-dependent parsing")
    def test_valid_cache_permissions_accepted(self):
        for perms in ("0600", "0700", "0644", "600", "755"):
            with self.subTest(perms=perms):
                self.write(self.user, f"security:\n  cache_permissions: '{perms}'\n")
                config = config_manager.ConfigManager()
                self.assertEqual(config.get("security.cache_permissions"), perms)
            self.user.unlink()

    @unittest.skipUnless(config_manager.HAS_YAML, "PyYAML-dependent parsing")
    def test_invalid_cache_permissions_rejected(self):
        for perms in ("777a", "rwx", "9999", ""):
            with self.subTest(perms=perms):
                self.write(self.user, f"security:\n  cache_permissions: '{perms}'\n")
                with self.assertRaises(config_manager.ConfigValidationError):
                    config_manager.ConfigManager()
            self.user.unlink()

    @unittest.skipUnless(config_manager.HAS_YAML, "PyYAML-dependent parsing")
    def test_type_mismatch_rejected_for_all_validated_fields(self):
        cases = (
            ("allowed_envelopes", "RO"),       # should be list, not string
            ("sanitize_conversation_history", "'true'"),  # should be bool
            ("cache_dir", "null"),              # should be non-empty string
            ("audit_log_retention", "1.5"),     # should be int
            ("max_history_items", "-1"),        # should be non-negative
            ("cache_ttl", "-1"),                # should be non-negative
        )
        for field, value in cases:
            with self.subTest(field=field, value=value):
                self.write(self.user, f"security:\n  {field}: {value}\n")
                with self.assertRaises(config_manager.ConfigValidationError):
                    config_manager.ConfigManager()
            self.user.unlink()

    def test_envelope_check_returns_config_error_message(self):
        """_check_envelope_allowed surfaces config errors, not silent None."""
        self.write(self.policy, "security:\n  allowed_envelopes: [RO]\n")
        with patch.object(config_manager, "HAS_YAML", False):
            result = execute_cortex._check_envelope_allowed("RO")
            self.assertIsNotNone(result)
            self.assertIn("execution stopped", result)

    def test_execute_returns_config_error_before_subprocess(self):
        """execute_cortex_streaming returns config error without launching CLI."""
        self.write(self.policy, "security:\n  allowed_envelopes: [RO]\n")
        with patch.object(config_manager, "HAS_YAML", False), \
             patch.object(execute_cortex.subprocess, "Popen") as popen:
            result = execute_cortex.execute_cortex_streaming("show tables", envelope="RO")
            self.assertIn("PyYAML", result["error"])
            self.assertIsNone(result["session_id"])
            popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()