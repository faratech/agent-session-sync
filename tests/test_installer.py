import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import contextlib
import http.client
import http.server
import importlib.util
import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_session_sync import releases

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("installer", str(ROOT / "install.py"))
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)

FAKE_CRONTAB = """#!/bin/sh
case "$1" in
 -l) [ -f "$CRONTAB_FILE" ] && cat "$CRONTAB_FILE" && exit 0; echo "no crontab for test" >&2; exit 1;;
 -r) rm -f "$CRONTAB_FILE";;
 -) cat > "$CRONTAB_FILE";;
esac
"""


@contextlib.contextmanager
def other_package():
    """installer.load() imports the package of a tree anew; the other tests keep the one they imported."""
    modules = {name: module for name, module in sys.modules.items() if name.partition(".")[0] == "agent_session_sync"}
    try:
        yield
    finally:
        for name in [n for n in sys.modules if n.partition(".")[0] == "agent_session_sync"]:
            del sys.modules[name]
        sys.modules.update(modules)


class ArchiveTests(unittest.TestCase):
    def archive(self, names):
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w:gz") as archive:
            for name in names:
                info = tarfile.TarInfo(name)
                info.size = 1
                archive.addfile(info, io.BytesIO(b"x"))
        return data.getvalue()

    def test_extract_strips_the_root_and_refuses_escapes(self):
        with tempfile.TemporaryDirectory() as directory:
            installer.extract(self.archive(["repo-sha/agent_session_sync/cli.py"]), directory)
            self.assertTrue((Path(directory) / "agent_session_sync/cli.py").is_file())
            for bad in (["repo-sha/../escape.py"], ["repo-sha/a.py", "other/b.py"]):
                with self.assertRaises(OSError):
                    installer.extract(self.archive(bad), directory)
            self.assertFalse((Path(directory).parent / "escape.py").exists())

    def test_extract_refuses_empty_segments_and_windows_separators(self):
        # Issues #120 and #93
        with tempfile.TemporaryDirectory() as directory:
            outside = Path(directory) / "outside"
            outside.mkdir()
            destination = Path(directory) / "dest"
            destination.mkdir()
            for bad in ("repo-sha/" + "/" + str(outside / "evil.py").lstrip("/"), "repo-sha//" + str(outside / "evil.py"),
                        "repo-sha/..\\..\\evil.txt", "repo-sha/C:\\evil.txt", "repo-sha/./a.py", "repo-sha/a//b.py"):
                with self.subTest(name=bad):
                    with self.assertRaises(OSError):
                        installer.extract(self.archive(["repo-sha/ok.py", bad]), destination)
            self.assertEqual(list(outside.iterdir()), [])
            self.assertFalse((Path(directory) / "evil.txt").exists())
            # Ordinary trees, with directory entries, still unpack.
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode="w:gz") as archive:
                for name in ("repo-sha/", "repo-sha/agent_session_sync/"):
                    info = tarfile.TarInfo(name)
                    info.type = tarfile.DIRTYPE
                    archive.addfile(info)
                info = tarfile.TarInfo("repo-sha/agent_session_sync/cli.py")
                info.size = 1
                archive.addfile(info, io.BytesIO(b"x"))
            installer.extract(data.getvalue(), destination)
            self.assertTrue((destination / "agent_session_sync/cli.py").is_file())

    def test_swap_restores_the_old_tree_when_the_new_one_cannot_move_in(self):
        # Issue #121
        with tempfile.TemporaryDirectory() as directory:
            prefix = Path(directory)
            (prefix / "current").mkdir()
            (prefix / "current/marker").write_text("old")
            staged = prefix / ".staging-x"
            staged.mkdir()
            real = os.replace
            def locked(source, target):
                if source == str(staged):
                    raise PermissionError("locked")
                return real(source, target)
            with mock.patch.object(installer.os, "replace", locked), mock.patch.object(installer.time, "sleep"):
                with self.assertRaises(OSError):
                    installer.swap(staged, prefix)
            self.assertEqual((prefix / "current/marker").read_text(), "old")
            self.assertFalse((prefix / "previous").exists())
            # Hooks run at any time: between two attempts the old tree is in place.
            refusals, there = [1, 1], []

            def busy(source, target):
                if source == str(staged) and refusals:
                    refusals.pop()
                    raise PermissionError("locked")
                return real(source, target)
            with mock.patch.object(installer.os, "replace", busy), \
                 mock.patch.object(installer.time, "sleep", lambda seconds: there.append((prefix / "current/marker").is_file())):
                installer.swap(staged, prefix)
            self.assertEqual(there, [True, True])
            self.assertFalse((prefix / "current/marker").exists())
            self.assertTrue((prefix / "previous/marker").is_file())
            if os.name != "nt":
                self.assertEqual((prefix / "current").stat().st_mode & 0o777, prefix.stat().st_mode & 0o777)
            # An installer that was killed between the renames: the only good tree is not deleted.
            (prefix / "current").rename(prefix / ".staging-y")
            with mock.patch.object(installer.os, "replace", locked), mock.patch.object(installer.time, "sleep"):
                with self.assertRaises(OSError):
                    installer.swap(staged, prefix)
            self.assertEqual((prefix / "current/marker").read_text(), "old")

    def test_the_new_tree_is_on_the_disk_before_it_takes_its_place(self):
        """After a power loss the renames can be there and the contents of the files not."""
        with tempfile.TemporaryDirectory() as directory:
            prefix = Path(directory)
            (prefix / ".staging-x/package").mkdir(parents=True)
            for name in ("run.py", "package/a.py", "package/b.py"):
                (prefix / ".staging-x" / name).write_text(name)
            expected, flushed = {os.stat(str(p)).st_ino for p in (prefix / ".staging-x").rglob("*.py")}, set()
            replace, fsync = os.replace, os.fsync

            def renamed(old, new):
                self.assertLessEqual(expected, flushed)
                replace(old, new)

            def flush(descriptor):
                flushed.add(os.fstat(descriptor).st_ino)
                fsync(descriptor)
            with mock.patch.object(installer.os, "replace", renamed), mock.patch.object(installer.os, "fsync", flush):
                installer.swap(prefix / ".staging-x", prefix)
            self.assertEqual((prefix / "current/package/a.py").read_text(), "package/a.py")

    def test_a_read_only_file_is_flushed_on_windows_as_well(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "package/LICENSE"
            path.parent.mkdir()
            path.write_text("text")
            path.chmod(0o444)
            with mock.patch.object(installer, "WINDOWS", True):
                installer.flush(Path(directory))
            self.assertTrue(path.stat().st_mode & 0o200)

    def test_an_old_tree_that_cannot_be_deleted_is_no_obstacle(self):
        with tempfile.TemporaryDirectory() as directory:
            prefix = Path(directory)
            for name in ("current", "previous", ".staging-x"):
                (prefix / name).mkdir()
                (prefix / name / "marker").write_text(name)
            with mock.patch.object(installer.shutil, "rmtree"):
                installer.swap(prefix / ".staging-x", prefix)
            self.assertEqual([(prefix / name / "marker").read_text() for name in ("current", "previous")], [".staging-x", "current"])

    @other_package()
    def test_a_sync_that_does_not_end_is_waited_for_and_then_left_alone(self):
        installer.load(ROOT)
        from agent_session_sync import store
        waits = []

        @contextlib.contextmanager
        def busy(directory, dry_run=False, wait=0):
            waits.append(wait)
            raise store.Busy("another sync is already running")
            yield
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()) as output, \
             mock.patch.object(store, "single_flight", busy), self.assertRaises(installer.Later):
            with installer.exclusive(directory):
                self.fail("it was not locked")
        self.assertEqual((waits, output.getvalue()), ([2, 300], "waiting for the running sync to finish\n"))

    def test_what_killed_installers_left_is_removed_a_day_later(self):
        with tempfile.TemporaryDirectory() as directory:
            prefix = Path(directory)
            for name in (".staging-old", ".download-old", ".staging-new", "current"):
                (prefix / name / "folder").mkdir(parents=True)
                if name != ".staging-new":
                    os.utime(str(prefix / name), (time.time() - 90000,) * 2)
            installer.sweep(prefix)
            self.assertEqual(sorted(os.listdir(directory)), [".staging-new", "current"])

    def test_vet_refuses_incomplete_trees(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(OSError):
                installer.vet(directory)
            installer.stage_from(ROOT, Path(directory) / "tree")
            self.assertTrue(installer.vet(Path(directory) / "tree"))


class DownloadTests(unittest.TestCase):
    def test_a_prefix_that_cannot_be_written_is_reported(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()) as output:
            blocked = Path(directory) / "file"
            blocked.write_text("in the way")
            self.assertEqual(installer.main(["--source", str(ROOT), "--prefix", str(blocked / "prefix")]), 1)
            self.assertIn("cannot install into " + str(blocked / "prefix"), output.getvalue())

    def test_a_cut_off_download_fails_cleanly_and_leaves_nothing_behind(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()) as output, \
             mock.patch.object(installer, "fetch", side_effect=http.client.IncompleteRead(b"x", 10)):
            for ref in ("v9.9.9", "0" * 40):  # while resolving the ref, and while downloading the source
                with self.subTest(ref=ref):
                    self.assertEqual(installer.main(["--ref", ref, "--prefix", directory]), 1)
                    self.assertIn("cannot download faratech/agent-session-sync@" + ref, output.getvalue())
                    self.assertEqual(os.listdir(directory), [])

    def test_a_damaged_download_is_reported(self):
        packed = io.BytesIO()
        with tarfile.open(fileobj=packed, mode="w:gz") as archive:
            info = tarfile.TarInfo("repo/file")
            info.size = 100000
            archive.addfile(info, io.BytesIO(os.urandom(info.size)))
        whole = packed.getvalue()
        for data in (whole[:len(whole) // 2], whole[:300] + b"x" * 300 + whole[600:], b"<html>"):
            for extra, status in (([], 1), (["--unattended", "2.4.0"], installer.TRY_LATER)):
                with self.subTest(size=len(data), extra=extra), tempfile.TemporaryDirectory() as directory, \
                     contextlib.redirect_stdout(io.StringIO()) as output, mock.patch.object(installer, "fetch", return_value=data):
                    self.assertEqual(installer.main(["--ref", "0" * 40, "--prefix", directory] + extra), status)
                    self.assertIn("cannot download", output.getvalue())
                    self.assertEqual(os.listdir(directory), [])

    def test_a_download_ends_when_it_is_slow_or_large_or_cut_off(self):
        class Slow(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "1000")
                self.end_headers()
                try:
                    for _ in range(10 if self.path == "/cut" else 1000):
                        self.wfile.write(b"x")
                        self.wfile.flush()
                        time.sleep(0.05 if self.path == "/slow" else 0)
                except OSError:
                    pass

            def log_message(self, *args):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with mock.patch.dict(os.environ, no_proxy="127.0.0.1"):
            for module in (installer, releases):
                fetch = lambda path, timeout=5: module.fetch("http://127.0.0.1:{}{}".format(server.server_address[1], path), timeout)
                with self.subTest(module.__name__):
                    self.assertEqual(fetch("/"), b"x" * 1000)
                    started = time.monotonic()
                    with self.assertRaisesRegex(OSError, "slow|timed out"):  # a busy machine can pause for all of it
                        fetch("/slow", 0.3)
                    self.assertLess(time.monotonic() - started, 15)
                    with self.assertRaises(OSError):
                        fetch("/cut")
                    with mock.patch.object(module, "DOWNLOAD_BYTES", 500), self.assertRaisesRegex(OSError, "large"):
                        fetch("/")

    def test_a_home_with_a_percent_sign(self):
        with mock.patch.object(installer, "data_home", return_value=Path("/home/100%s")), contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(SystemExit):
                installer.main(["--help"])
        self.assertIn("100%s", output.getvalue())

    def test_the_ref_is_quoted_when_it_is_resolved(self):
        answer = json.dumps({"sha": "0" * 40}).encode("utf-8")
        with mock.patch.object(installer, "fetch", return_value=answer) as fetch:
            for ref, path in (("feature#2", "feature%232"), ("100%", "100%25"), ("release/2.x", "release/2.x")):
                self.assertEqual(installer.resolve(ref), "0" * 40)
                self.assertEqual(fetch.call_args[0][0], installer.API + "/commits/" + path)


class DetectionTests(unittest.TestCase):
    """detect() on synthetic settings, with no crontab or scheduled task to read."""

    def detect(self, home, commands, tasks=False, windows=False):
        settings = Path(home) / ".claude/settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [dict(type="command", **c) for c in commands]}]}}), encoding="utf-8")
        environment = {"HOME": str(home), "USERPROFILE": str(home), "XDG_CONFIG_HOME": str(Path(home) / "config"),
                       "AGENT_SESSION_SYNC_STATE_DIR": str(Path(home) / "from-environment"),
                       "CLAUDE_CONFIG_DIR": str(settings.parent), "COPILOT_HOME": str(Path(home) / "copilot")}
        with other_package(), mock.patch.dict(os.environ, environment), \
             mock.patch.object(installer.shutil, "which", return_value=None), mock.patch.object(installer, "WINDOWS", windows), \
             mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0 if tasks else 1, "", "")):
            return installer.detect(ROOT)

    def test_state_directory_is_read_from_quoted_windows_commands(self):
        from agent_session_sync import ownership
        from agent_session_sync.automation import shell_command
        for directory in ("C:\\state dir\\sync", "D:\\sync", "\\\\server\\share\\sync", "C:\\o'brien\\sync",
                          "C:\\O\u2019Brien\\sync", "C:\\\u2018a\u2019 \u201ab\u201b'\\sync"):
            argv = ["C:\\Program Files\\Python\\python.exe", "C:\\tools\\agent-session-sync.py", "--state-dir", directory, "hook"]
            for command in (shell_command(argv, windows=True), shell_command(argv, windows=False), shell_command(argv, powershell=True), argv):
                with self.subTest(command=command), mock.patch.object(installer, "WINDOWS", True):
                    words = installer._owned_words(command, ownership)
                    self.assertEqual(words[1], argv[1])
                    self.assertEqual(installer._state_option(words), directory)
        self.assertEqual(installer._state_option(["x", "--state-dir=/a", "--state-dir", "/b"]), "/b")
        self.assertIsNone(installer._state_option(["x", "--quiet", "--state-dir"]))

    def test_powershell_words_double_every_character_it_reads_as_a_quote(self):
        from agent_session_sync.automation import shell_command
        for quote in "'\u2018\u2019\u201a\u201b":
            self.assertEqual(shell_command(["O" + quote + "B"], powershell=True), "& 'O" + quote * 2 + "B'")

    def test_checkout_is_recognized_in_a_quoted_windows_command(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory).resolve() / "check out"
            (checkout / ".git").mkdir(parents=True)
            (checkout / ".git/config").write_text("[remote]\n url = https://github.com/faratech/agent-session-sync\n")
            command = '"python.exe" "{}" "hook"'.format(checkout / "agent-session-sync.py")
            found = self.detect(directory, [{"command": command}], windows=True)
            self.assertEqual(found["checkouts"], {str(checkout)})

    def test_copilot_powershell_text_does_not_name_a_second_directory(self):
        from agent_session_sync.automation import shell_command
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "o'brien"
            argv = ["python3", "/opt/agent-session-sync.py", "--state-dir", str(state), "hook"]
            found = self.detect(directory, [{"bash": shell_command(argv, windows=False), "powershell": shell_command(argv, powershell=True)}])
            self.assertEqual((found["state_dir"], found["ambiguous"], found["hooks"]), (state, [], True))

    def test_claude_hooks_written_for_powershell_name_the_state_directory(self):
        from agent_session_sync.automation import shell_command
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "o'brien"
            command = shell_command(["python.exe", "agent-session-sync.py", "--state-dir", str(state), "hook"], powershell=True)
            found = self.detect(directory, [{"command": command, "shell": "powershell"}], tasks=True, windows=True)
            self.assertEqual((found["state_dir"], found["ambiguous"], found["assumed"]), (state, [], False))
            # Any other PowerShell line is not read for a directory.
            found = self.detect(directory, [{"command": command + " | Out-Null"}], tasks=True, windows=True)
            self.assertEqual((found["ambiguous"], found["assumed"], found["hooks"]), ([], True, True))

    def test_relative_directory_is_not_guessed(self):
        # The shell expanded it, relative to a directory or variable the installer does not know.
        with tempfile.TemporaryDirectory() as directory:
            found = self.detect(directory, [{"command": "python3 /opt/agent-session-sync.py --state-dir $SYNC_ROOT/state hook"}])
            self.assertEqual([str(path) for path, _ in found["ambiguous"]], [str(Path("$SYNC_ROOT/state"))])

    def test_scheduled_task_without_hooks_is_reported_as_a_guess(self):
        from agent_session_sync.automation import shell_command
        with tempfile.TemporaryDirectory() as directory:
            found = self.detect(directory, [], tasks=True, windows=True)
            self.assertTrue(found["scheduler"] and found["assumed"])
            self.assertEqual(found["state_dir"], Path(directory) / "from-environment")
            command = shell_command(["python.exe", "agent-session-sync.py", "--state-dir", str(Path(directory) / "named"), "hook"], windows=True)
            found = self.detect(directory, [{"command": command}], tasks=True, windows=True)
            self.assertFalse(found["assumed"])
            self.assertEqual(found["state_dir"], Path(directory) / "named")


class WindowsLauncherTests(unittest.TestCase):
    PROFILE = "C:\\Users\\Jos\u00e9"
    PYTHON = "\\Programs\\Python\\Python312\\python.exe"
    SCRIPT = "\\current\\agent-session-sync.py"

    def launcher(self, script, executable, encoding="cp850"):
        environ = {"LOCALAPPDATA": self.PROFILE + "\\AppData\\Local", "USERPROFILE": self.PROFILE}
        return installer.windows_launcher(script, executable, environ, encoding)

    def test_paths_below_the_profile_are_read_the_same_in_every_code_page(self):
        local = self.PROFILE + "\\AppData\\Local"
        script = '"%LOCALAPPDATA%\\agent-session-sync\\current\\agent-session-sync.py"'
        for executable, expected in ((local + self.PYTHON, '"%LOCALAPPDATA%' + self.PYTHON + '"'),
                                     (local.upper() + self.PYTHON, '"%LOCALAPPDATA%' + self.PYTHON + '"'),
                                     (self.PROFILE + "\\AppData\\Roaming\\uv\\python.exe", '"%USERPROFILE%\\AppData\\Roaming\\uv\\python.exe"')):
            with self.subTest(executable=executable):
                body = self.launcher(local + "\\agent-session-sync" + self.SCRIPT, executable)
                self.assertEqual(body, "@echo off\r\n{} {} %*\r\n".format(expected, script).encode("ascii"))

    def test_ascii_paths_are_written_out_with_percent_signs_doubled(self):
        body = self.launcher("D:\\100%\\sync" + self.SCRIPT, "C:\\Python" + self.PYTHON)
        self.assertEqual(body, ('@echo off\r\n"C:\\Python' + self.PYTHON + '" "D:\\100%%\\sync' + self.SCRIPT + '" %*\r\n').encode("ascii"))

    def test_a_script_elsewhere_is_found_from_the_launcher(self):
        # Neither the longer name of another profile nor a missing variable may match.
        for folder in ("D:\\Gr\u00f6\u00dfe", self.PROFILE + "2", "D:\\\u0414\u0430\u043d\u043d\u044b\u0435"):
            with self.subTest(folder=folder):
                lines = self.launcher(folder + self.SCRIPT, "C:\\Python\\python.exe").decode("ascii").split("\r\n")
                self.assertEqual(lines[-2:], ['"C:\\Python\\python.exe" "%here%..\\current\\agent-session-sync.py" %*', ""])
                self.assertLess(lines.index(":here"), lines.index('set "here=%~dp0"'))
                self.assertEqual(lines[-3], "call :here")

    def test_an_interpreter_elsewhere_uses_the_code_page_of_the_console_when_it_can(self):
        script, german, russian = "C:\\sync" + self.SCRIPT, "D:\\Gr\u00f6\u00dfe\\python.exe", "D:\\\u0414\u0430\u043d\u043d\u044b\u0435\\python.exe"
        self.assertIn(german, self.launcher(script, german).decode("cp850"))
        self.assertIn(russian, self.launcher(script, russian, "cp866").decode("cp866"))
        self.assertIn(russian, self.launcher(script, russian).decode("utf-8"))
        self.assertIn(german, self.launcher(script, german, "no-such-codec").decode("utf-8"))

    def test_launchers_are_written_as_bytes(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(installer, "WINDOWS", True):
            current = Path(directory) / "current"
            for path in installer.launchers(current, Path(directory) / "bin"):
                body = path.read_bytes()
                self.assertEqual(body, installer.windows_launcher(current / (path.stem + ".py"), sys.executable, os.environ))
                self.assertNotIn(b"\r\r", body)

    @unittest.skipUnless(os.name == "nt", "runs cmd.exe")
    def test_a_launcher_below_a_folder_that_is_not_ascii_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            prefix = Path(directory) / "Jos\u00e9"
            result = subprocess.run([sys.executable, str(ROOT / "install.py"), "--source", str(ROOT), "--prefix", str(prefix),
                                     "--managed", "--no-automation"], capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            env = dict(os.environ, PATH=str(prefix / "bin"))
            for name in ('"{}"'.format(prefix / "bin/agent-session-sync.cmd"), "agent-session-sync", '"agent-session-sync"'):
                with self.subTest(name=name):
                    result = subprocess.run(name + " --version", shell=True, cwd=directory, env=env, capture_output=True, text=True, timeout=60)
                    self.assertEqual((result.returncode, result.stdout.strip()), (0, installer.vet(ROOT)), result.stderr)


@unittest.skipUnless(os.name == "nt", "requires Windows ACLs")
class WindowsInheritanceTests(unittest.TestCase):
    def test_install_and_update_inherit_prefix_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            prefix = Path(directory) / "install"
            prefix.mkdir()
            subprocess.run(["icacls", str(prefix), "/grant", "*S-1-1-0:(OI)(CI)(RX)"],
                           check=True, capture_output=True)
            for _ in range(2):
                result = subprocess.run([sys.executable, str(ROOT / "install.py"), "--source", str(ROOT),
                                         "--prefix", str(prefix), "--managed", "--no-automation"],
                                        capture_output=True, text=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                for relative in ("current", "current/agent-session-sync.py", "current/agent_session_sync/cli.py"):
                    path = prefix / relative
                    # Read the DACL through .NET so the check does not depend on
                    # Windows PowerShell being able to load its Security module.
                    script = """
$ErrorActionPreference = 'Stop'
$path = $env:ACL_TEST_PATH
$access = [System.Security.AccessControl.AccessControlSections]::Access
if ([System.IO.Directory]::Exists($path)) {
    $acl = [System.IO.Directory]::GetAccessControl($path, $access)
} else {
    $acl = [System.IO.File]::GetAccessControl($path, $access)
}
$readExecute = [System.Security.AccessControl.FileSystemRights]::ReadAndExecute
foreach ($rule in $acl.GetAccessRules($false, $true, [System.Security.Principal.SecurityIdentifier])) {
    if ($rule.IdentityReference.Value -eq 'S-1-1-0' -and $rule.AccessControlType -eq 'Allow' -and
        ($rule.FileSystemRights -band $readExecute) -eq $readExecute) {
        exit 0
    }
}
throw "Expected inherited Everyone read and execute permissions on $path"
"""
                    env = dict(os.environ, ACL_TEST_PATH=str(path))
                    check = subprocess.run(["powershell.exe", "-NoProfile", "-Command", script],
                                           env=env, capture_output=True, text=True, timeout=30)
                    self.assertEqual(check.returncode, 0, str(path) + check.stdout + check.stderr)


class InPlace(unittest.TestCase):
    """A home with applications and a crontab of its own, for installers and all they start."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp()).resolve()
        self.home, self.state = self.base / "home", self.base / "state"
        (self.home / ".claude/projects").mkdir(parents=True)
        (self.home / ".codex/sessions").mkdir(parents=True)
        self.state.mkdir()
        bin_dir = self.base / "bin"
        bin_dir.mkdir()
        (bin_dir / "crontab").write_text(FAKE_CRONTAB)
        for name in ("claude", "codex"):
            (bin_dir / name).write_text("#!/bin/sh\necho '{} 1.0'\n".format(name))
        for path in bin_dir.iterdir():
            path.chmod(0o755)
        self.crontab = self.base / "crontab"
        self.env = {"HOME": str(self.home), "PATH": str(bin_dir) + os.pathsep + "/usr/bin:/bin",
                    "XDG_DATA_HOME": str(self.home / ".local/share"), "XDG_CONFIG_HOME": str(self.home / ".config"),
                    "XDG_STATE_HOME": str(self.home / ".local/state"), "AGENT_SESSION_SYNC_STATE_DIR": str(self.state),
                    "CRONTAB_FILE": str(self.crontab), "PYTHONPATH": str(self.base / "site")}
        # Root's default state directory is the real one, whatever HOME says. The installer and all it
        # starts run as an ordinary user would, so none of them can refresh this machine's automation.
        (self.base / "site").mkdir()
        (self.base / "site/sitecustomize.py").write_text("import os\nos.geteuid = lambda: 1000\n")

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.base), ignore_errors=True)

    def install(self, *extra):
        result = subprocess.run([sys.executable, str(ROOT / "install.py"), "--source", str(ROOT)] + list(extra),
                                env=self.env, cwd=str(self.base), capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def custom_install(self, state):
        """Automation installed with --state-dir and routes, from a shell that named neither since."""
        del self.env["AGENT_SESSION_SYNC_STATE_DIR"]
        self.env["XDG_STATE_HOME"] = str(self.base / "elsewhere")
        config = self.base / "my.json"
        config.write_text(json.dumps({"routes": [{"from": "codex", "to": "claude"}], "retention_days": 9}))
        result = subprocess.run([sys.executable, str(ROOT / "agent-session-sync.py"), "install", "--state-dir", str(state), "--config", str(config)],
                                env=self.env, cwd=str(self.base), capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def commands(self):
        hooks = json.loads((self.home / ".claude/settings.json").read_text())["hooks"]
        return [h["command"] for groups in hooks.values() for g in groups for h in g["hooks"]]


@unittest.skipIf(os.name == "nt", "exercises cron and POSIX launchers")
class UpdateInPlaceTests(InPlace):
    def test_v1_automation_is_moved_to_the_managed_install(self):
        old = self.base / "v1/agent-session-sync.py"
        command = "/usr/bin/python3 {} --quiet".format(old)
        self.crontab.write_text("# agent-session-sync — old\n*/2 * * * * {} >> /tmp/x.log 2>&1\n".format(command))
        settings = self.home / ".claude/settings.json"
        settings.write_text(json.dumps({"model": "opus", "hooks": {event: [{"matcher": "", "hooks": [{"type": "command", "command": command}]}]
                                                                   for event in ("SessionStart", "Stop")}}))
        output = self.install()
        self.assertIn("scheduler=True hooks=True memories=False", output)
        current = self.home / ".local/share/agent-session-sync/current/agent-session-sync.py"
        cron = self.crontab.read_text()
        self.assertNotIn(str(old), cron)
        self.assertIn(str(current), cron)
        hooks = json.loads(settings.read_text())["hooks"]
        commands = [h["command"] for groups in hooks.values() for g in groups for h in g["hooks"]]
        self.assertTrue(commands and all(str(current) in c for c in commands), commands)
        self.assertEqual(json.loads(settings.read_text())["model"], "opus")
        self.assertIn("Automation already configured.", self.install())
        launcher = self.home / ".local/bin/agent-session-sync"
        self.assertEqual(subprocess.run([str(launcher), "--version"], env=self.env, capture_output=True, text=True).stdout.strip(),
                         installer.vet(ROOT))

    def test_update_keeps_the_state_directory_and_config_of_the_installed_commands(self):
        for name in ("custom", "with space 100%"):  # cron escapes the percent sign
            with self.subTest(name=name):
                self.tearDown()
                self.setUp()
                state = self.base / name
                self.custom_install(state)
                output = self.install("--managed")
                self.assertIn("(state {})".format(state), output)
                current = str(Path(os.path.realpath(str(self.home))) / ".local/share/agent-session-sync/current/agent-session-sync.py")
                line = [line for line in self.crontab.read_text().splitlines() if not line.startswith("#")]
                self.assertEqual(len(line), 1)
                commands = self.commands() + [line[0].split(None, 5)[5].replace("\\%", "%")]
                self.assertEqual(len(commands), 3)
                for command in commands:
                    words = shlex.split(command)
                    self.assertEqual(words[1], current)
                    self.assertEqual(words[words.index("--state-dir") + 1], str(state))
                    self.assertEqual(words[words.index("--config") + 1], str(state / "automation-config.json"))
                saved = json.loads((state / "automation-config.json").read_text())
                self.assertEqual([(r["from"], r["to"]) for r in saved["routes"]], [("codex", "claude")])
                self.assertEqual(saved["retention_days"], 9)
                self.assertFalse((self.base / "elsewhere").exists())

    def test_commands_naming_different_state_directories_stop_the_update(self):
        state = self.base / "custom"
        self.custom_install(state)
        stale = self.base / "stale"
        settings = self.home / ".claude/settings.json"
        settings.write_text(settings.read_text().replace(str(state), str(stale)))
        before = settings.read_text(), self.crontab.read_text()
        for extra in ([], ["--dry-run"]):
            result = subprocess.run([sys.executable, str(ROOT / "install.py"), "--source", str(ROOT), "--managed"] + extra,
                                    env=self.env, cwd=str(self.base), capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            for expected in ("{} (crontab)".format(state), "{} ({})".format(stale, settings), "--state-dir"):
                self.assertIn(expected, result.stdout)
            self.assertEqual(list((self.home / ".local/share/agent-session-sync").iterdir()), [])
        self.assertEqual((settings.read_text(), self.crontab.read_text()), before)
        # Code alone does not need the directory, and naming it settles the question.
        self.install("--managed", "--no-automation")
        self.assertEqual((settings.read_text(), self.crontab.read_text()), before)
        self.install("--managed", "--state-dir", str(state))
        self.assertTrue(all(str(state) in command and str(stale) not in command for command in self.commands()))
        self.install("--managed")

    def test_a_hook_file_of_a_harness_that_is_gone_does_not_stop_the_update(self):
        """Setup leaves it as it is, so it can name a directory automation has moved away from."""
        state = self.base / "custom"
        self.custom_install(state)
        stale = self.home / ".copilot/hooks/agent-session-sync.json"
        stale.parent.mkdir(parents=True)
        command = "/usr/bin/python3 /old/agent-session-sync.py --state-dir {} hook --harness copilot --event stop".format(self.base / "old")
        stale.write_text(json.dumps({"version": 1, "hooks": {"agentStop": [{"type": "command", "bash": command}]}}))
        self.assertIn("(state {})".format(state), self.install("--managed"))
        self.assertTrue(all(str(state) in command for command in self.commands()))

    def test_cli_only_machines_get_no_new_automation(self):
        self.assertIn("no automation found", self.install())
        self.assertFalse(self.crontab.exists())
        self.assertFalse((self.home / ".claude/settings.json").exists())
        self.assertTrue((self.home / ".local/share/agent-session-sync/current/agent_session_sync/cli.py").is_file())

    def test_dry_run_changes_nothing(self):
        self.crontab.write_text("*/2 * * * * /usr/bin/python3 /old/agent-session-sync.py --quiet\n")
        before = self.crontab.read_text()
        self.assertIn("would refresh automation", self.install("--dry-run"))
        self.assertEqual(self.crontab.read_text(), before)
        self.assertFalse((self.home / ".local/share/agent-session-sync/current").exists())


if __name__ == "__main__":
    unittest.main()
