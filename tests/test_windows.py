"""Windows behavior, emulated so that it is tested on every platform."""
import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import contextlib
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree

from test_sync import Workspace
from agent_session_sync import automation, discovery
from agent_session_sync import io as io_module
from agent_session_sync.discovery import find_executable
from agent_session_sync.io import json_bytes
from agent_session_sync.ownership import MEMORY, SESSION, command_owner


@contextlib.contextmanager
def windows(*modules):
    """os.name is "nt" for these modules only: pathlib refuses to work when it changes for everyone."""
    with contextlib.ExitStack() as stack:
        for module in modules:
            stack.enter_context(mock.patch.object(module, "os", types.SimpleNamespace(**dict(vars(os), name="nt"))))
        yield


class ExecutableLookup(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        for name in ("project", "tools", "empty"):
            (self.base / name).mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(str(self.base / "project"))

    def program(self, folder):
        path = self.base / folder / "codex.cmd"
        path.write_text("echo codex\n", encoding="utf-8")
        path.chmod(0o755)
        return str(path)

    def find(self, path, explicit=None):
        def which(name):
            # shutil.which on Windows: the current directory comes before PATH.
            folders = [""] if os.path.dirname(name) else [os.curdir, path]
            return next((c for c in (os.path.join(f, name + e) for f in folders for e in ("", ".cmd")) if os.path.isfile(c)), None)
        registry = types.SimpleNamespace(HKEY_CURRENT_USER=1, HKEY_LOCAL_MACHINE=2, OpenKey=mock.Mock(side_effect=OSError))
        with windows(discovery, io_module), mock.patch.object(discovery.shutil, "which", which), \
             mock.patch.object(discovery, "executable_candidates", return_value=[]), mock.patch.dict(sys.modules, winreg=registry), \
             mock.patch.dict(os.environ, {"PATH": path, "PATHEXT": ".com;.exe;.bat;.cmd"}):
            return find_executable("codex", explicit)

    def test_a_harness_is_never_taken_from_the_current_directory(self):
        planted, installed = self.program("project"), self.program("tools")
        for explicit in (None, "codex", "codex.cmd"):
            with self.subTest(explicit=explicit):
                self.assertIsNone(self.find(str(self.base / "empty"), explicit))
                self.assertEqual(self.find(str(self.base / "tools"), explicit), installed)
        # A configured path is the user's own choice.
        self.assertEqual(self.find(str(self.base / "empty"), planted), planted)


class ScheduledTask(unittest.TestCase):
    NAMESPACE = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

    def check(self, document, command):
        root = ElementTree.fromstring(document)
        self.assertEqual(root.find(".//t:Exec/t:Command", self.NAMESPACE).text, command[0])
        self.assertEqual(root.find(".//t:Exec/t:Arguments", self.NAMESPACE).text, automation.shell_command(command[1:], windows=True))
        for setting in ("DisallowStartIfOnBatteries", "StopIfGoingOnBatteries"):
            self.assertEqual(root.find("t:Settings/t:" + setting, self.NAMESPACE).text, "false", setting)

    def test_the_task_runs_on_battery_whatever_the_command_length(self):
        for state in ("C:\\s", "C:\\" + "long name\\" * 30 + "state"):
            command = ["C:\\Python\\pythonw.exe", "C:\\sync.py", "--state-dir", state, "sync", "--quiet"]
            arguments, definition = automation.schtasks_create("agent-session-sync", command, 2)
            self.assertEqual(arguments, ["schtasks", "/Create", "/TN", "agent-session-sync", "/F", "/XML"])
            self.check(definition.encode("utf-16"), command)

    def test_install_registers_the_definition(self):
        registered = []
        def run(arguments, **options):
            registered.append((arguments, Path(arguments[-1]).read_bytes()))
        with tempfile.TemporaryDirectory() as state, windows(automation), mock.patch.object(automation.subprocess, "run", run), \
             mock.patch.object(automation, "entry_command", return_value=["python.exe", "C:\\sync.py"]), \
             mock.patch.object(automation.legacy, "_pythonw", return_value="pythonw.exe"):
            automation.setup({}, state, {}, no_hooks=True)
            self.assertEqual(len(registered), 1)
            arguments, document = registered[0]
            self.assertEqual(arguments[-2], "/XML")
            self.assertFalse(os.path.exists(arguments[-1]))
            directory = str(Path(state).absolute())
            self.check(document, ["pythonw.exe", "C:\\sync.py", "--state-dir", directory, "--config",
                                  str(Path(directory) / "automation-config.json"), "sync", "--quiet"])


class ClaudeHookShell(Workspace):
    def setUp(self):
        super().setUp()
        for adapter in self.adapters.values():
            adapter.options["settings"] = str(self.base / adapter.endpoint / "settings.json")

    @contextlib.contextmanager
    def machine(self, known=(), path="", variable=""):
        with windows(automation, io_module), mock.patch.object(automation, "GIT_BASH", known, create=True), \
             mock.patch.dict(os.environ, {"PATH": path, "PATHEXT": ".EXE", "CLAUDE_CODE_GIT_BASH_PATH": variable}):
            yield

    def file(self, relative):
        path = self.base / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
        path.chmod(0o755)
        return str(path)

    def hooks(self, harness="claude"):
        document = json.loads(Path(self.adapters[harness].options["settings"]).read_text(encoding="utf-8"))
        return [h for groups in document.get("hooks", {}).values() for g in groups for h in g["hooks"]]

    def setup(self, **options):
        return automation.setup(self.adapters, self.state, {}, no_cron=True, memories=True, **options)

    def test_hooks_use_powershell_only_without_git_bash(self):
        bash = self.file("Git/bin/bash.exe")
        unrelated = {"type": "command", "command": "echo mine"}
        settings = Path(self.adapters["claude"].options["settings"])
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_bytes(json_bytes({"hooks": {"Stop": [{"matcher": "", "hooks": [unrelated]}]}}))
        # Git Bash is absent, present, and removed again; each install replaces the other form.
        for known in ((), (bash,), ()):
            with self.subTest(known=known), self.machine(known=known):
                self.setup()
                self.assertFalse([change for change in self.setup() if "hooks" in change])
                ours = [h for h in self.hooks() if h != unrelated]
                self.assertEqual(sorted(command_owner(h["command"]) for h in ours), [SESSION, SESSION, MEMORY])
                for hook in ours:
                    if known:
                        self.assertNotIn("shell", hook)
                        self.assertTrue(hook["command"].startswith('"'), hook)
                    else:
                        self.assertEqual(hook["shell"], "powershell")
                        self.assertTrue(hook["command"].startswith("& '"), hook)
                # Which shell the other harnesses use does not depend on Git Bash.
                self.assertTrue(all("shell" not in h and h["command"].startswith('"') for h in self.hooks("muse")))
        for known in ((), (bash,)):
            for uninstalling in ((), (bash,)):
                with self.subTest(installed=known, uninstalling=uninstalling):
                    with self.machine(known=known):
                        self.setup()
                    with self.machine(known=uninstalling):
                        self.setup(uninstall=True)
                    self.assertEqual(self.hooks(), [unrelated])

    def test_git_bash_is_found_where_claude_looks(self):
        bash = self.file("Git/bin/bash.exe")
        git = os.path.dirname(self.file("Git/cmd/git.EXE"))
        missing = str(self.base / "missing/bash.exe")
        environment = {"env": {"CLAUDE_CODE_GIT_BASH_PATH": bash}}
        for expected, settings, machine in (
                (False, {}, {}), (False, {}, {"known": (missing,), "variable": missing}), (False, {"env": "unusable"}, {}),
                (True, {}, {"known": (missing, bash)}), (True, {}, {"variable": bash}), (True, environment, {}),
                (True, {}, {"path": git}), (True, {}, {"variable": missing, "path": git})):
            with self.subTest(settings=settings, machine=machine), self.machine(**machine):
                self.assertIs(automation.git_bash(settings), expected)


if __name__ == "__main__":
    unittest.main()
