"""Windows behavior, emulated so that it is tested on every platform."""
import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import contextlib
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree

from agent_session_sync import automation, discovery
from agent_session_sync import io as io_module
from agent_session_sync.discovery import find_executable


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


if __name__ == "__main__":
    unittest.main()
