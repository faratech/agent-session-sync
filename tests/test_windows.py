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

from agent_session_sync import discovery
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


if __name__ == "__main__":
    unittest.main()
