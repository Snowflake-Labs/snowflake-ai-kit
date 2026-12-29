#!/usr/bin/env python3
"""Behaviour tests for install.sh and install.ps1.

Each test runs the real installer in a temporary HOME with stub `snow` and `cortex`
commands on PATH, so nothing is installed. The `cortex` stub records its calls.
install.ps1 tests run when PowerShell (pwsh) is available.
"""

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
AIM_SOURCE = "https://github.com/Snowflake-Labs/cortex-code-migrations/tree/main/plugin"
PWSH = shutil.which("pwsh")
# The stub CLIs are shell scripts, so these tests run on macOS and Linux (install.ps1 via pwsh).
POSIX = os.name == "posix"

CORTEX_STUB = """#!/bin/sh
echo "$*" >> "$STUB_LOG"
if [ "$1 $2" = "plugin list" ]; then
  [ -d "$HOME/.snowflake/cortex/plugins/snowflake-migration" ] && echo "  snowflake-migration v2.52.5 [enabled, managed]"
  exit 0
fi
if [ "$1 $2" = "plugin install" ]; then
  [ "${STUB_AIM_RC:-0}" = 0 ] && sh "$STUB_MAKE_AIM"
  exit "${STUB_AIM_RC:-0}"
fi
exit 0
"""

# `codex plugin list` also prints rows for plugins that aren't installed. Tests put this
# plugin's row in $HOME/codex.row; the other rows must never count as this plugin.
CODEX_STUB = """#!/bin/sh
case "$1 $2" in
  "plugin marketplace") echo "snowflake-ai-kit" ;;
  "plugin list")
    echo "snowflake-cortex-code@other-kit  installed, enabled  1.0.0  /path"
    echo "other-snowflake-cortex-code@snowflake-ai-kit  installed, enabled  1.0.0  /path"
    cat "$HOME/codex.row" ;;
  "plugin add")
    echo "$3" >> "$HOME/codex.log"
    echo "$3  installed, enabled  3.7.2  /path" > "$HOME/codex.row" ;;
esac
"""

# Lays down a fake AIM plugin whose dependency installers record that they ran.
MAKE_AIM = """#!/bin/sh
d="$HOME/.snowflake/cortex/plugins/snowflake-migration/hooks"
mkdir -p "$d"
printf '#!/bin/sh\\necho deps >> "$STUB_LOG"\\nexit "${STUB_DEPS_RC:-0}"\\n' > "$d/install-dependencies.sh"
printf 'Add-Content -Path $env:STUB_LOG -Value deps\\nexit [int]$env:STUB_DEPS_RC\\n' > "$d/install-dependencies.ps1"
"""

# Installs the cortex stub where Cortex Code's own install script puts it.
PUT_CORTEX_IN_LOCAL_BIN = """mkdir -p "$HOME/.local/bin"
cp "$HOME/cortex.stub" "$HOME/.local/bin/cortex"
"""


def strip_ansi(text):
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


class InstallerHarness:
    """Runs one installer against stub CLIs and reports output and cortex calls."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="installer_test_"))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.tmp / ".snowflake").mkdir()
        (self.tmp / ".snowflake" / "connections.toml").write_text("")
        self.log = self.tmp / "cortex.log"
        self.make_aim = self.tmp / "make_aim.sh"
        self.make_aim.write_text(MAKE_AIM)
        for name, body in (("cortex", CORTEX_STUB), ("snow", "#!/bin/sh\nexit 0\n")):
            stub = self.bin / name
            stub.write_text(body)
            stub.chmod(0o755)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_installer(self, *args, aim_listed=False, aim_rc=0, deps_rc=0, scai=False):
        env = {
            "HOME": str(self.tmp),
            "USERPROFILE": str(self.tmp),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "STUB_LOG": str(self.log),
            "STUB_AIM_RC": str(aim_rc),
            "STUB_DEPS_RC": str(deps_rc),
            "STUB_MAKE_AIM": str(self.make_aim),
        }
        env.update(getattr(self, "extra_env", {}))
        if aim_listed:
            subprocess.run(["sh", str(self.make_aim)], env=env, check=True)
        if scai:
            stub = self.bin / "scai"
            stub.write_text("#!/bin/sh\nexit 0\n")
            stub.chmod(0o755)
        result = subprocess.run(self.command(*args), env=env, cwd=self.tmp,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return result.returncode, strip_ansi(result.stdout + result.stderr), calls

    def aim_installs(self, calls):
        return [c for c in calls if c.startswith("plugin install")]

    # The flag's name differs per installer; subclasses set FLAG.

    def test_default_run_never_touches_aim(self):
        rc, out, calls = self.run_installer()
        self.assertEqual(rc, 0, out)
        self.assertEqual(calls, [], "default run must not call cortex at all")
        self.assertNotIn("AIM", out)

    def test_include_aim_installs_the_aim_plugin_and_its_dependencies(self):
        rc, out, calls = self.run_installer(self.FLAG)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.aim_installs(calls), [f"plugin install {AIM_SOURCE}"])
        # Headless Cortex sessions skip AIM's SessionStart hook, so the installer runs
        # AIM's own dependency installer (scai) itself.
        self.assertEqual(calls.count("deps"), 1, calls)
        self.assertIn("Snowflake AIM plugin installed", out)
        self.assertIn("SnowConvert AI (scai) installed", out)

    def test_include_aim_skips_when_already_installed(self):
        rc, out, calls = self.run_installer(self.FLAG, aim_listed=True, scai=True)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.aim_installs(calls), [])
        self.assertNotIn("deps", calls)
        self.assertIn("Snowflake AIM plugin already installed", out)

    def test_include_aim_repairs_missing_scai(self):
        rc, out, calls = self.run_installer(self.FLAG, aim_listed=True)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.aim_installs(calls), [])
        self.assertEqual(calls.count("deps"), 1, calls)

    def test_failed_dependency_install_warns_and_explains_retry(self):
        rc, out, calls = self.run_installer(self.FLAG, deps_rc=1)
        self.assertEqual(rc, 0, out)
        self.assertIn("Could not install SnowConvert AI (scai)", out)
        self.assertIn("install-dependencies", out)
        self.assertIn("All done!", out)

    def test_failed_aim_install_keeps_cortex_and_explains_retry(self):
        rc, out, calls = self.run_installer(self.FLAG, aim_rc=1)
        self.assertEqual(rc, 0, out)
        self.assertIn("Cortex Code CLI (cortex) already installed", out)
        self.assertIn(f"cortex plugin install {AIM_SOURCE}", out)
        self.assertNotIn("deps", calls)
        self.assertIn("All done!", out)

    def test_check_reports_aim_status_only_with_flag(self):
        _, out, calls = self.run_installer(self.CHECK)
        self.assertNotIn("AIM", out)
        self.assertEqual(calls, [])
        _, out, calls = self.run_installer(self.CHECK, self.FLAG, aim_listed=True)
        self.assertIn("Snowflake AIM plugin installed", out)
        self.assertEqual(self.aim_installs(calls), [])

    def add_codex_stub(self, status):
        stub = self.bin / "codex"
        stub.write_text(CODEX_STUB)
        stub.chmod(0o755)
        (self.tmp / "codex.row").write_text(f"snowflake-cortex-code@snowflake-ai-kit  {status}\n")

    def run_with_codex(self):
        rc, out, _ = self.run_installer()
        self.assertEqual(rc, 0, out)
        log = self.tmp / "codex.log"
        return out, log.read_text().splitlines() if log.exists() else []

    def test_codex_plugin_listed_as_not_installed_is_added_once(self):
        self.add_codex_stub("not installed           /path/installed")
        out, adds = self.run_with_codex()
        self.assertEqual(adds, ["snowflake-cortex-code@snowflake-ai-kit"], out)
        self.assertIn("Codex plugin installed (snowflake-cortex-code)", out)
        out, adds = self.run_with_codex()
        self.assertEqual(len(adds), 1, out)
        self.assertIn("Codex plugin already installed", out)

    def test_disabled_codex_plugin_is_left_alone(self):
        self.add_codex_stub("installed, disabled  3.7.2  /path")
        out, adds = self.run_with_codex()
        self.assertEqual(adds, [], out)
        self.assertIn("Codex plugin already installed", out)

    def test_help_documents_flag(self):
        _, out, _ = self.run_installer(self.HELP)
        self.assertIn(self.FLAG, out)
        self.assertIn("AIM", out)


@unittest.skipUnless(POSIX, "stub CLIs need a POSIX shell")
class InstallShTests(InstallerHarness, unittest.TestCase):
    FLAG, CHECK, HELP = "--include-aim", "--check", "--help"

    def run_without_snow(self, **tools):
        """Each tool that can install snow logs its call, then exits 1 unless given a script."""
        (self.bin / "snow").unlink()
        log = self.tmp / "tools.log"
        for name in ("pipx", "pip3", "pip", "brew"):
            stub = self.bin / name
            stub.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\n{tools.get(name, "exit 1")}\n')
            stub.chmod(0o755)
        rc, out, _ = self.run_installer()
        return rc, out, log.read_text().splitlines()

    def test_snow_install_tries_the_next_tool_when_one_fails(self):
        # Homebrew's pip3 refuses with "error: externally-managed-environment".
        rc, out, tools = self.run_without_snow(brew="exit 0")
        self.assertEqual(rc, 0, out)
        self.assertEqual(tools, ["pipx install snowflake-cli", "pip3 install snowflake-cli",
                                 "pip install snowflake-cli", "brew tap snowflakedb/snowflake-cli",
                                 "brew install snowflake-cli"])
        self.assertIn("Snowflake CLI installed via brew", out)
        self.assertIn("All done!", out)

    def test_snow_install_stops_at_the_first_tool_that_works(self):
        rc, out, tools = self.run_without_snow(pipx="exit 0")
        self.assertEqual(rc, 0, out)
        self.assertEqual(tools, ["pipx install snowflake-cli"])

    def test_snow_install_stops_the_installer_when_every_tool_fails(self):
        rc, out, tools = self.run_without_snow()
        self.assertEqual(rc, 1, out)
        self.assertEqual(tools, ["pipx install snowflake-cli", "pip3 install snowflake-cli",
                                 "pip install snowflake-cli", "brew tap snowflakedb/snowflake-cli"])
        self.assertIn("Could not install Snowflake CLI", out)
        self.assertNotIn("All done!", out)

    @unittest.skipIf(signal.getsignal(signal.SIGINT) == signal.SIG_IGN, "Ctrl-C is ignored here")
    def test_ctrl_c_during_snow_install_does_not_try_the_next_tool(self):
        # Like pip, the stub exits 1 on Ctrl-C instead of dying from the signal.
        rc, out, tools = self.run_without_snow(pipx="kill -INT $PPID\nexit 1", pip3="exit 0")
        self.assertEqual(rc, 130, out)
        self.assertEqual(tools, ["pipx install snowflake-cli"])

    def command(self, *args):
        return ["bash", str(REPO_ROOT / "install.sh"), *args]

    def stub_download(self, script=None, cli=CORTEX_STUB):
        """Start without cortex. curl prints Cortex Code's install script, or fails."""
        (self.bin / "cortex").rename(self.tmp / "cortex.stub")
        (self.tmp / "cortex.stub").write_text(cli)
        (self.tmp / "download.sh").write_text(script or "")
        curl = self.bin / "curl"
        curl.write_text('#!/bin/sh\ncat "$HOME/download.sh"\n' if script else "#!/bin/sh\nexit 6\n")
        curl.chmod(0o755)

    def test_cortex_that_is_missing_or_cannot_start_is_not_reported_as_installed(self):
        for case, setup in (
            ("download fails", {}),
            # Cortex Code's script leaves a binary built for another system in place.
            ("cannot start", {"script": PUT_CORTEX_IN_LOCAL_BIN + "exit 1\n", "cli": "#!/bin/sh\nexit 127\n"}),
        ):
            with self.subTest(case):
                self.tearDown()
                self.setUp()
                self.stub_download(**setup)
                rc, out, _ = self.run_installer()
                self.assertNotEqual(rc, 0, out)
                self.assertIn("Could not install Cortex Code CLI", out)
                self.assertNotIn("Cortex Code CLI installed", out)
                self.assertNotIn("All done!", out)

    def test_fresh_cortex_outside_path_installs_aim(self):
        self.stub_download(PUT_CORTEX_IN_LOCAL_BIN)
        # Only cortex is looked up in ~/.local/bin; other CLIs there stay undetected.
        self.add_codex_stub("not installed")
        (self.tmp / ".local" / "bin").mkdir(parents=True)
        (self.bin / "codex").rename(self.tmp / ".local" / "bin" / "codex")
        rc, out, calls = self.run_installer(self.FLAG)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.aim_installs(calls), [f"plugin install {AIM_SOURCE}"], out)
        self.assertIn("Snowflake AIM plugin installed", out)
        self.assertIn("Open a new terminal", out)
        self.assertFalse((self.tmp / "codex.log").exists(), out)

    def test_cortex_installed_by_a_script_that_then_fails_counts_as_installed(self):
        # Without a terminal, Cortex Code's script fails at its PATH question, after installing.
        self.stub_download(PUT_CORTEX_IN_LOCAL_BIN + "exit 1\n")
        rc, out, _ = self.run_installer()
        self.assertEqual(rc, 0, out)
        self.assertIn("Cortex Code CLI installed", out)
        self.assertIn("All done!", out)

    def test_signal_during_cortex_install_stops_the_installer(self):
        # macOS bash 3.2 carries on after Ctrl-C when the download's shell exits 130 itself.
        self.stub_download(PUT_CORTEX_IN_LOCAL_BIN + 'exit "$STUB_EXIT"\n')
        for signal_exit in (130, 143):  # SIGINT, SIGTERM
            with self.subTest(signal_exit):
                self.extra_env = {"STUB_EXIT": str(signal_exit)}
                rc, out, calls = self.run_installer(self.FLAG)
                self.assertEqual(rc, signal_exit, out)
                self.assertEqual(calls, [], out)
                self.assertNotIn("All done!", out)


@unittest.skipUnless(POSIX and PWSH, "needs pwsh on macOS or Linux")
class InstallPs1Tests(InstallerHarness, unittest.TestCase):
    FLAG, CHECK, HELP = "-IncludeAim", "-Check", "-Help"

    def command(self, *args):
        return [PWSH, "-NoProfile", "-NonInteractive", "-File", str(REPO_ROOT / "install.ps1"), *args]

    def test_finds_scai_where_aim_installs_it_on_windows(self):
        # AIM puts scai in %LOCALAPPDATA%\snowconvertai\bin and adds that to the user PATH,
        # which the current window doesn't see until a new terminal.
        scai = self.tmp / "AppData" / "Local" / "snowconvertai" / "bin" / "scai.cmd"
        scai.parent.mkdir(parents=True)
        scai.write_text("")
        self.extra_env = {"LOCALAPPDATA": str(self.tmp / "AppData" / "Local")}
        rc, out, calls = self.run_installer(self.FLAG, aim_listed=True)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("deps", calls)

    # Steps of Cortex Code's own install script. After installing, it normally leaves tar's exit
    # code, which is an error when tar can't create a symlink. A missing archive stands in for that.
    TAR_OK = "& tar --version | Out-Null\n"
    TAR_FAILS = "& tar -xf no-such-package.tar.gz 2>&1 | Out-Null\n"
    PUT_CORTEX_ON_PATH = 'Copy-Item "$HOME/cortex.stub" "$HOME/bin/cortex"\n'
    PUT_CORTEX_IN_LOCALAPPDATA = (
        'New-Item -ItemType Directory "$env:LOCALAPPDATA/cortex/bin" | Out-Null\n'
        'Copy-Item "$HOME/cortex.stub" "$env:LOCALAPPDATA/cortex/bin/cortex.cmd"\n'
    )

    def stub_download(self, script=None, cli=CORTEX_STUB):
        """Start without cortex. Invoke-WebRequest saves Cortex Code's install script, or fails."""
        (self.bin / "cortex").rename(self.tmp / "cortex.stub")
        (self.tmp / "cortex.stub").write_text(cli)
        self.stub_web_request(script)

    def stub_web_request(self, script=None):
        (self.tmp / "download.ps1").write_text((script or "") + 'Write-Host "Installation complete!"\n')
        self.extra_env = {"TEMP": str(self.tmp), "LOCALAPPDATA": str(self.tmp / "AppData" / "Local")}
        body = 'Copy-Item "$HOME/download.ps1" $OutFile' if script else 'throw "download failed"'
        stub = f"function Invoke-WebRequest {{ param($Uri, $OutFile, [switch]$UseBasicParsing) {body} }}"
        self.command = lambda *args: [
            PWSH, "-NoProfile", "-NonInteractive", "-Command",
            f"{stub}; & '{REPO_ROOT / 'install.ps1'}' {' '.join(args)}"]

    def test_fresh_cortex_counts_as_installed_whatever_exit_code_its_script_leaves(self):
        for case, tar in (("tar works", self.TAR_OK), ("tar exits nonzero", self.TAR_FAILS)):
            with self.subTest(case):
                self.tearDown()
                self.setUp()
                self.stub_download(self.PUT_CORTEX_ON_PATH + tar)
                rc, out, _ = self.run_installer()
                self.assertEqual(rc, 0, out)
                self.assertIn("Installation complete!", out)
                self.assertIn("Cortex Code CLI installed", out)
                self.assertNotIn("Open a new terminal", out)
                self.assertIn("All done!", out)

    def test_cortex_that_is_missing_or_cannot_start_is_not_reported_as_installed(self):
        for case, setup in (
            ("download fails", {}),
            ("script stops early", {"script": "exit 1\n"}),
            ("script installs nothing", {"script": self.TAR_OK}),
            ("exits with an error", {"script": self.PUT_CORTEX_ON_PATH + self.TAR_OK, "cli": "#!/bin/sh\nexit 1\n"}),
            # PowerShell throws here, and the exit code is still tar's 0.
            ("cannot start", {"script": self.PUT_CORTEX_ON_PATH + self.TAR_OK, "cli": "#!/no/such/shell\n"}),
        ):
            with self.subTest(case):
                self.tearDown()
                self.setUp()
                self.stub_download(**setup)
                rc, out, _ = self.run_installer()
                self.assertNotEqual(rc, 0, out)
                self.assertIn("Could not install Cortex Code CLI", out)
                self.assertNotIn("Cortex Code CLI installed", out)
                self.assertNotIn("All done!", out)

    def test_fresh_cortex_outside_path_installs_aim(self):
        for case, answer in (
            ("PATH question declined", ""),
            # Read-Host throws without a terminal to ask on.
            ("PATH question fails", 'Read-Host "Add to PATH?"\n'),
        ):
            with self.subTest(case):
                self.tearDown()
                self.setUp()
                self.stub_download(self.TAR_OK + self.PUT_CORTEX_IN_LOCALAPPDATA + answer)
                rc, out, calls = self.run_installer(self.FLAG)
                self.assertEqual(rc, 0, out)
                self.assertIn("Open a new terminal", out)
                self.assertEqual(self.aim_installs(calls), [f"plugin install {AIM_SOURCE}"], out)
                self.assertIn("Snowflake AIM plugin installed", out)
                self.assertIn("All done!", out)

    def test_cortex_already_on_path_is_not_downloaded_or_started(self):
        self.stub_web_request(self.TAR_FAILS)
        rc, out, calls = self.run_installer()
        self.assertEqual(rc, 0, out)
        self.assertIn("Cortex Code CLI (cortex) already installed", out)
        self.assertNotIn("Installation complete!", out)
        self.assertEqual(calls, [], out)


NODE = shutil.which("node")


@unittest.skipUnless(NODE, "node not installed")
class NpxEntryPointTests(unittest.TestCase):
    """bin/install.mjs maps flags to the right installer and never runs a shell string."""

    def plan(self, os_name, *args):
        script = (
            "import(process.argv[1]).then(m => {"
            " try { console.log(JSON.stringify(m.installPlan(process.argv[2], process.argv.slice(3)))); }"
            " catch (e) { console.log(JSON.stringify({error: e.message})); } })"
        )
        out = subprocess.run(
            [NODE, "-e", script, (REPO_ROOT / "bin" / "install.mjs").as_uri(), os_name, *args],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout
        return json.loads(out)

    def test_windows_gets_powershell_switches(self):
        plan = self.plan("win32", "--include-aim", "--with-codex", "--check")
        self.assertEqual(plan["file"], "install.ps1")
        self.assertEqual(plan["args"], ["-IncludeAim", "-WithCodex", "-Check"])

    def test_unix_keeps_bash_flags(self):
        plan = self.plan("darwin", "--include-aim", "--with-claude")
        self.assertEqual(plan["file"], "install.sh")
        self.assertEqual(plan["args"], ["--include-aim", "--with-claude"])

    def test_unknown_flag_is_rejected(self):
        self.assertIn("error", self.plan("linux", "--include-aim; rm -rf ~"))


if __name__ == "__main__":
    unittest.main()
