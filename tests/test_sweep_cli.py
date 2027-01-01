"""Regressions for the 2026-10-30 sweep: CLI contracts."""
import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import contextlib
import hashlib
import http.client
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_session_sync import cli, releases
from agent_session_sync.adapters import BUILTINS
from agent_session_sync.cli import main
from agent_session_sync.discovery import discover
from agent_session_sync.io import json_bytes

REPO = Path(__file__).resolve().parent.parent
SHA = "0123456789abcdef0123456789abcdef01234567"


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class SweepCliTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.state = self.base / "state"
        # Every harness points into the temporary directory; nothing real is read.
        harnesses = {name: {"home": str(self.base / name), "executable": sys.executable} for name in BUILTINS}
        self.config = self.base / "config.json"
        self.config.write_bytes(json_bytes({"harnesses": harnesses}))
        self.prefix = ["--state-dir", str(self.state), "--config", str(self.config)]

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main(argv)
        return status, out.getvalue(), err.getvalue()

    def test_update_memories_is_refused_not_ignored(self):
        # Issue #95
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("network")):
            status, _, err = self.run_main(self.prefix + ["update", "--memories"])
        self.assertEqual(status, 1)
        self.assertIn("install --memories", err)

    def test_update_honors_json_and_quiet(self):
        # Issue #96
        installer = b'"""agent-session-sync installer: test"""\nprint("x")\n'
        narration = "source: test\nagent-session-sync 9.9.9 is installed.\n"
        def urlopen(request, timeout=None):
            return FakeResponse(installer)
        completed = subprocess.CompletedProcess([], 0, narration, None)
        with mock.patch("urllib.request.urlopen", urlopen), \
             mock.patch.object(cli.subprocess, "run", return_value=completed) as run, \
             mock.patch.object(cli.subprocess, "call", side_effect=AssertionError("inherits stdout")):
            status, out, _ = self.run_main(self.prefix + ["--json", "update", "--unsigned", "--ref", SHA])
            self.assertEqual(status, 0)
            document = json.loads(out)
            self.assertEqual((document["commit"], document["status"]), (SHA, 0))
            self.assertIn("agent-session-sync 9.9.9 is installed.", document["output"])
            status, out, err = self.run_main(self.prefix + ["update", "--unsigned", "--quiet", "--ref", SHA])
            self.assertEqual((status, out, err), (0, "", ""))
            self.assertIn("--ref", run.call_args[0][0])
            run.return_value = subprocess.CompletedProcess([], 3, "install step failed\n", None)
            status, out, err = self.run_main(self.prefix + ["update", "--unsigned", "--quiet", "--ref", SHA])
            self.assertEqual((status, out), (3, ""))
            self.assertIn("install step failed", err)

    def test_update_keeps_the_prefix_of_a_managed_install_and_never_names_another_folder(self):
        spec = importlib.util.spec_from_file_location("installer_for_prefix", str(REPO / "install.py"))
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        def command(root):
            with mock.patch.object(cli, "__file__", str(root / "agent_session_sync/cli.py")), \
                 mock.patch("urllib.request.urlopen", lambda request, timeout=None: FakeResponse(b'"""agent-session-sync installer"""')), \
                 mock.patch.object(cli.subprocess, "call", return_value=0) as call:
                self.assertEqual(self.run_main(self.prefix + ["update", "--unsigned", "--ref", SHA])[0], 0)
            return call.call_args[0][0]
        def staged(name):
            root = self.base.resolve() / name
            root.mkdir(parents=True)
            installer.stage_from(REPO, root)  # exactly what an install holds
            return root
        managed = staged("opt/current")
        (managed / "__pycache__").mkdir()
        words = command(managed)
        self.assertEqual(words[words.index("--prefix") + 1], str(managed.parent))
        # The installer would delete each of these: checkouts and folders that hold anything else.
        for extra in (".git", "tests", "notes.txt"):
            with self.subTest(extra=extra):
                other = staged(extra + "-parent/current")
                (other / extra).mkdir()
                self.assertNotIn("--prefix", command(other))
        self.assertNotIn("--prefix", command(staged("agent-session-sync")))
        self.assertNotIn("--prefix", command(REPO))

    def test_update_installs_the_newest_release(self):
        installer = b'"""agent-session-sync installer: test"""'
        for tag, version, status, runs in (("v99.0.0", "99.0.0", 0, 1), ("v" + cli.__version__, cli.__version__, 0, 1), ("v0.0.1", "0.0.1", 0, 0),
                                           ("nightly", None, 1, 0)):
            asked = []

            def urlopen(request, timeout=None):
                asked.append(request.full_url.split("/", 3)[3])
                return FakeResponse(json.dumps({"tag_name": tag}).encode() if asked[-1].endswith("latest") else
                                    json.dumps({"sha": SHA}).encode() if "/commits/" in asked[-1] else installer)
            with self.subTest(tag), mock.patch("urllib.request.urlopen", urlopen), mock.patch.object(cli.subprocess, "call", return_value=0) as call, \
                 mock.patch.object(releases, "manifest", return_value={"install.py": hashlib.sha256(installer).hexdigest()}) as manifest:
                code, out, _ = self.run_main(self.prefix + ["update"])
                self.assertEqual((code, call.call_count), (status, runs))
                if runs:  # the same version is installed again, which repairs an install
                    self.assertIn(tag, call.call_args[0][0])  # which the installer looks up again, and takes nothing else for it
                    self.assertEqual(manifest.call_args[0][0], tag)
                    self.assertTrue(asked[1].endswith("/commits/" + tag), asked)
                elif not status:
                    self.assertIn("nothing was installed", out)
                call.reset_mock()
                code, out, _ = self.run_main(self.prefix + ["update", "--check", "--json"])
                self.assertEqual((code, call.call_count), (status, 0))
                if not status:
                    self.assertEqual(json.loads(out), {"installed": cli.__version__, "release": version, "update_available": tag == "v99.0.0"})
        self.assertEqual(self.run_main(self.prefix + ["update", "--check", "--ref", "main"])[0], 1)

    def test_a_checkout_never_updates_itself(self):
        self.state.mkdir()
        (self.state / "automation-config.json").write_text("{}")
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("network")):
            self.assertEqual(self.run_main(self.prefix + ["sync", "--quiet"])[0], 0)
        self.assertFalse((self.state / "self-update.json").exists())

    def test_the_update_uses_a_python_with_output(self):
        base = self.base / "python"
        base.mkdir()
        for name in ("python.exe", "pythonw.exe"):
            (base / name).write_bytes(b"")
        with mock.patch.object(releases.sys, "executable", str(base / "pythonw.exe")):
            self.assertEqual(releases.console_python(), str(base / ("python.exe" if os.name == "nt" else "pythonw.exe")))

    def test_a_cut_off_installer_download_is_reported(self):
        for error in (http.client.IncompleteRead(b"x", 10), http.client.BadStatusLine("x")):
            with self.subTest(error=error), mock.patch("urllib.request.urlopen", side_effect=error):
                status, out, _ = self.run_main(self.prefix + ["--json", "update", "--unsigned", "--ref", SHA])
                self.assertEqual(status, 1)
                self.assertIn("cannot fetch the installer", json.loads(out)["error"])

    def test_the_ref_is_quoted_when_it_is_resolved(self):
        for ref, path in (("feature#2", "feature%232"), ("100%", "100%25"), ("my branch", "my%20branch"), ("release/2.x", "release/2.x")):
            requested = []
            def urlopen(request, timeout=None):
                requested.append(request.selector)
                raise OSError("no network")
            with self.subTest(ref=ref), mock.patch("urllib.request.urlopen", urlopen):
                self.assertEqual(self.run_main(self.prefix + ["update", "--unsigned", "--ref", ref])[0], 1)
                self.assertEqual([p.split("/commits/")[1] for p in requested], [path])

    @unittest.skipIf(os.name == "nt", "uses a POSIX shell script as the harness")
    def test_undecodable_version_banner_falls_back(self):
        # Issue #112
        fake = self.base / "bin" / "codex"
        fake.parent.mkdir()
        fake.write_text("#!/bin/sh\nprintf '\\377\\376 codex\\n'\n", encoding="utf-8")
        fake.chmod(0o755)
        config = {"harnesses": {name: {"enabled": False} for name in BUILTINS}}
        config["harnesses"]["codex"] = {"home": str(self.base / "codex"), "executable": str(fake)}
        installations = discover(config, refresh=True, directory=self.state)
        self.assertEqual(len(installations), 1)
        self.assertIn("codex", installations[0].version)
        self.config.write_bytes(json_bytes(config))
        status, out, _ = self.run_main(self.prefix + ["--refresh", "doctor"])
        self.assertEqual(status, 0)
        self.assertIn("codex", out)

    @unittest.skipIf(os.name == "nt", "closed-pipe semantics differ on Windows")
    def test_closed_stdout_exits_quietly(self):
        # Issue #116
        read, write = os.pipe()
        os.close(read)
        try:
            process = subprocess.run([sys.executable, str(REPO / "agent-session-sync.py")] + self.prefix + ["doctor"],
                                     stdout=write, stderr=subprocess.PIPE, timeout=60)
        finally:
            os.close(write)
        self.assertEqual(process.returncode, 1)
        self.assertEqual(process.stderr, b"")

    def test_json_usage_errors_are_json(self):
        # Issue #117
        for argv in (["--json", "badcmd"], ["--json", "show"], ["show", "--json"], ["--json", "list", "--days", "x"]):
            with self.subTest(argv=argv):
                status, out, err = self.run_main(self.prefix + argv)
                self.assertEqual(status, 2)
                self.assertIn("error", json.loads(out))
                self.assertEqual(err, "")
        status, out, err = self.run_main(self.prefix + ["show"])
        self.assertEqual((status, out), (2, ""))
        self.assertIn("usage:", err)
        self.assertIn("error:", err)


if __name__ == "__main__":
    unittest.main()
