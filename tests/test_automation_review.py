import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import unittest
import venv
from pathlib import Path
from unittest import mock

from test_sync import Workspace
from agent_session_sync import automation, legacy, memory_sync
from agent_session_sync.adapters import Muse
from agent_session_sync.automation import setup, edit_hooks, command_is_ours, entry_command, shell_command
from agent_session_sync.cli import main
from agent_session_sync.discovery import Installation, load_config
from agent_session_sync.io import SyncError, json_bytes, resolved_workspace
from agent_session_sync.ownership import command_owner, cron_owner, SESSION, MEMORY
from agent_session_sync.store import single_flight


class AutomationReviewTests(Workspace):
    def setUp(self):
        super().setUp()
        for adapter in self.adapters.values():
            adapter.options["settings"] = str(self.base / adapter.endpoint / "settings.json")

    def test_memory_install_json_has_no_legacy_output(self):
        config = self.base / "config.json"
        config.write_bytes(json_bytes({"harnesses": {name: {"home": str(a.home), "settings": a.options["settings"], "executable": sys.executable} for name, a in self.adapters.items()}}))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = main(["install", "--memories", "--no-cron", "--dry-run", "--json", "--config", str(config), "--state-dir", str(self.state)])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(output.getvalue())["dry_run"])

    def test_memory_hook_captures_roots_and_works_without_terminal_environment(self):
        setup(self.adapters, self.state, {}, no_cron=True, memories=True)
        settings = Path(self.adapters["claude"].options["settings"])
        cfg = json.loads(settings.read_text(encoding="utf-8"))
        commands = [h["command"] for g in cfg["hooks"]["Stop"] for h in g["hooks"]]
        command = next(shlex.split(c) for c in commands if command_owner(c) == MEMORY)
        self.assertEqual(command[command.index("--state-dir") + 1], str(self.state))
        self.assertEqual(command[command.index("--codex-home") + 1], str(self.adapters["codex"].home))
        # Windows keys are case-insensitive (Python 3.8 reports SYSTEMROOT); Python needs it to start.
        env = {key: value for key, value in os.environ.items() if key.upper() in ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP")}
        env.update(HOME=str(self.base / "sanitized-home"), CODEX_HOME=str(self.base / "wrong-codex"),
                   CLAUDE_CONFIG_DIR=str(self.base / "wrong-claude"), AGENT_SESSION_SYNC_STATE_DIR=str(self.base / "wrong-state"))
        result = subprocess.run(command, cwd=str(self.project), env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.state / "memory-state.json").is_file())
        self.assertFalse((self.base / "wrong-state").exists())

    def test_plain_session_removal_preserves_memory_and_unrelated_mentions(self):
        adapter = self.adapters["claude"]
        path = Path(adapter.options["settings"])
        path.parent.mkdir(parents=True, exist_ok=True)
        memory = {"type": "command", "command": "python /site-packages/agent_session_sync/memory_sync.py --quiet"}
        unrelated = {"type": "command", "command": "echo 'agent_session_sync hook --quiet'"}
        cfg = {"hooks": {"Stop": [{"matcher": "", "hooks": [memory, unrelated]}]}}
        path.write_bytes(json_bytes(cfg))
        _, _, data, _ = edit_hooks(adapter, [sys.executable, "-m", "agent_session_sync"], uninstall=True)
        self.assertEqual(json.loads(data)["hooks"]["Stop"][0]["hooks"], [memory, unrelated])
        self.assertFalse(command_is_ours(memory))
        self.assertFalse(command_is_ours(unrelated))

    def test_command_and_cron_ownership_match_execution_not_mentions(self):
        cases = {
            "python3 /tmp/agent-session-sync.py --quiet": SESSION,
            "python3 -m agent_session_sync sync": SESSION,
            "python -m agent_session_sync.memory_sync --quiet": MEMORY,
            "python /site-packages/agent_session_sync/memory_sync.py --quiet": MEMORY,
            "echo 'python -m agent_session_sync --quiet'": None,
            "rg agent-session-sync.py /workspace": None,
            "python -c 'print(\"agent_session_sync\")' --quiet": None,
            "python /other/compat.py --quiet": None,
            '"C:\\Program Files\\Python\\python.exe" "C:\\tools\\agent-session-sync.py" --quiet': SESSION,
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                self.assertEqual(command_owner(command), expected)
                self.assertEqual(cron_owner("*/2 * * * * " + command), expected)
        self.assertIsNone(cron_owner("# agent-session-sync-unrelated"))
        self.assertEqual(cron_owner("@reboot python -m agent_session_sync"), SESSION)

    # Names sys.executable can have that were not recognized: free-threaded, debug, architecture and PyPy builds.
    INTERPRETERS = ("python3.14t", "python3.13d", "python3.14td", "python_d.exe", "pythonw_d.exe", "python3.14t.exe",
                    "python3.13-intel64", "python3.13-dbg", "python3-debug", "pypy3.10", "pypy3.10.exe", "graalpy", "graalpy24.1")

    def hook_commands(self, data):
        """Every command in a settings file that is ours."""
        found = []
        def walk(value):
            if isinstance(value, dict):
                found.extend(v for k, v in value.items() if k in ("command", "bash", "powershell") and command_owner(v) == SESSION)
                value = list(value.values())
            for item in value if isinstance(value, list) else ():
                walk(item)
        walk(json.loads(data))
        return found

    def test_every_interpreter_build_is_recognized_as_ours(self):
        for name in self.INTERPRETERS:
            argv = ["/opt/python/bin/" + name, "/opt/agent-session-sync.py", "--state-dir", "/data"]
            self.assertEqual(cron_owner("*/2 * * * * " + shell_command(argv + ["sync"], windows=False)), SESSION, name)
            for harness in ("claude", "agy", "muse", "copilot"):
                with self.subTest(interpreter=name, harness=harness):
                    adapter = self.adapters[harness]
                    path, _, data, _ = edit_hooks(adapter, argv)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                    self.assertFalse(edit_hooks(adapter, argv)[3])
                    _, _, removed, changed = edit_hooks(adapter, argv, uninstall=True)
                    self.assertTrue(changed)
                    self.assertNotIn("agent-session-sync", removed.decode("utf-8"))
                    path.unlink()
        for name in ("python3-config", "pythonista", "python.sh", "pytest", "pyenv", "ipython", "python-wrapper", "python3.13-dbg-config", "pypy-c-wrapper"):
            self.assertIsNone(command_owner([name, "/opt/agent-session-sync.py"]), name)

    def packaged(self, where, version=sys.version_info):
        """entry_command() of an installed package, which has no checkout script beside it:
        in the interpreter's own site-packages, the user's, or elsewhere (PYTHONPATH)."""
        library = self.base / "site-packages"
        package = library / "agent_session_sync"
        with mock.patch.object(automation, "__file__", str(package / "automation.py")), \
             mock.patch.object(legacy, "__file__", str(package / "legacy.py")), \
             mock.patch.object(automation.sys, "version_info", version), \
             mock.patch.object(automation.site, "ENABLE_USER_SITE", True), \
             mock.patch.object(automation.site, "getusersitepackages", return_value=str(library if where == "user" else self.base / "user")), \
             mock.patch.object(automation.site, "getsitepackages", return_value=[str(library)] if where == "own" else []):
            return entry_command()

    def test_packaged_commands_never_put_the_working_directory_on_the_import_path(self):
        script = [sys.executable, str(self.base / "site-packages" / "agent_session_sync" / "compat.py")]
        for where, version, expected in (("own", (3, 8), [sys.executable, "-I", "-m", "agent_session_sync"]),
                                         ("user", (3, 11), [sys.executable, "-P", "-m", "agent_session_sync"]),
                                         ("user", (3, 10), script), ("elsewhere", (3, 13), script)):
            with self.subTest(where=where, version=version):
                argv = self.packaged(where, version)
                self.assertEqual(argv, expected)
                self.assertEqual(command_owner(argv + ["hook"]), SESSION)
                self.assertEqual(command_owner(shell_command(argv + ["hook"])), SESSION)

    def test_packaged_hooks_run_in_a_project_with_modules_named_like_the_standard_library(self):
        hostile = self.base / "hostile"
        hostile.mkdir()
        for name in ("datetime", "copy", "json", "random"):
            (hostile / (name + ".py")).write_text("raise SystemExit('imported from the project')\n")
        source = Path(automation.__file__).resolve().parent
        site = self.base / "site-packages"
        shutil.copytree(str(source), str(site / "agent_session_sync"), ignore=shutil.ignore_patterns("__pycache__"))
        environment = self.base / "environment"
        venv.create(str(environment), with_pip=False, symlinks=os.name != "nt")
        python = str(environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
        library = subprocess.run([python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                                 check=True, capture_output=True, text=True).stdout.strip()
        shutil.copytree(str(site / "agent_session_sync"), str(Path(library) / "agent_session_sync"))
        ask = "import json; from agent_session_sync.automation import entry_command; print(json.dumps(entry_command()))"
        isolated = json.loads(subprocess.run([python, "-c", ask], cwd=str(self.base), check=True, capture_output=True, text=True).stdout)
        self.assertEqual(isolated[1:], ["-I", "-m", "agent_session_sync"])
        # PYTHONPATH stands in for the user site directory of a `pip install --user`.
        outside = dict(os.environ, PYTHONPATH=str(site))
        for command, env in ((isolated, os.environ), (self.packaged("user"), outside), (self.packaged("elsewhere"), outside)):
            with self.subTest(command=command):
                result = subprocess.run(command + ["--state-dir", str(self.state), "hook", "--harness", "claude", "--event", "stop", "--dry-run"],
                                        input="{}", cwd=str(hostile), env=env, capture_output=True, text=True, timeout=120)
                self.assertEqual((result.returncode, result.stdout.strip()), (0, "{}"), result.stderr)
        # Uninstalled without removing its hooks: exit status 2 would stop an agent from finishing.
        shutil.rmtree(str(Path(library) / "agent_session_sync"))
        result = subprocess.run(isolated + ["hook", "--harness", "claude", "--event", "stop"], input="{}", cwd=str(hostile), capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 1, result.stderr)

    @unittest.skipIf(os.name == "nt", "cron is POSIX-only")
    def test_old_module_commands_are_replaced_by_install_and_removed_by_uninstall(self):
        unrelated = "10 * * * * /usr/bin/unrelated-task"
        harnesses = ("claude", "agy", "muse", "copilot")
        for old_python in ("/opt/tools/bin/python", "/opt/tools/bin/python3.14t"):
            old = [old_python, "-m", "agent_session_sync", "--state-dir", str(self.state)]
            for where in ("own", "user", "elsewhere"):
                new = self.packaged(where)
                lines = [unrelated, "# agent-session-sync — old", "*/2 * * * * " + shell_command(old + ["sync", "--quiet"]) + " >> /tmp/x.log 2>&1"]
                def write(value):
                    lines[:] = value
                def seed():
                    for name in harnesses:
                        path = Path(self.adapters[name].options["settings"])
                        path.parent.mkdir(parents=True, exist_ok=True)
                        if path.exists():
                            path.unlink()
                        path.write_bytes(edit_hooks(self.adapters[name], old)[2])
                def installed():
                    return {name: self.hook_commands(Path(self.adapters[name].options["settings"]).read_bytes()) for name in harnesses}
                with self.subTest(old=old_python, where=where), mock.patch.object(automation, "entry_command", return_value=new), \
                     mock.patch.object(automation.shutil, "which", return_value="/usr/bin/crontab"), \
                     mock.patch.object(legacy, "_crontab_read", side_effect=lambda: list(lines)), \
                     mock.patch.object(legacy, "_crontab_write", side_effect=write):
                    seed()
                    for commands in installed().values():
                        self.assertTrue(commands and all(old_python in c for c in commands))
                    counts = {name: len(commands) for name, commands in installed().items()}
                    setup(self.adapters, self.state, {})
                    self.assertEqual({name: len(commands) for name, commands in installed().items()}, counts)
                    for commands in installed().values():
                        self.assertFalse([c for c in commands if old_python in c])
                    self.assertEqual(len(lines), 3)
                    self.assertIn(shell_command(new + ["--state-dir", str(self.state)]), lines[2])
                    self.assertEqual(setup(self.adapters, self.state, {}), [])
                    setup(self.adapters, self.state, {}, uninstall=True)
                    self.assertEqual((set(map(len, installed().values())), lines), ({0}, [unrelated]))
                    # Uninstall also recognizes the old commands themselves.
                    seed()
                    lines.append("*/2 * * * * " + shell_command(old + ["sync", "--quiet"]))
                    setup(self.adapters, self.state, {}, uninstall=True)
                    self.assertEqual((set(map(len, installed().values())), lines), ({0}, [unrelated]))

    def test_importing_the_cli_does_not_load_the_http_client(self):
        code = ("import sys; before = set(sys.modules); import agent_session_sync.cli; "
                "print(sorted({'urllib.request', 'http.client'} & (set(sys.modules) - before)))")
        result = subprocess.run([sys.executable, "-c", code], cwd=str(Path(__file__).resolve().parent.parent), capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), "[]", result.stderr)

    def test_legacy_entry_point_never_uses_old_network_updater(self):
        # --update delegates to the supported installer (install.py), never v1's script replacement.
        self.assertFalse(hasattr(legacy, "do_update") or hasattr(legacy, "_fetch"))
        with mock.patch("agent_session_sync.cli.update", return_value=0) as update, \
             mock.patch("agent_session_sync.cli.load_config", return_value={}), \
             mock.patch("sys.argv", ["legacy", "--update", "--dry-run"]):
            self.assertEqual(legacy.main(), 0)
        self.assertTrue(update.call_args[0][0].dry_run)

    def test_uninstall_cleans_recorded_harnesses_even_when_current_config_disables_them(self):
        setup(self.adapters, self.state, {}, no_cron=True)
        paths = [Path(a.options["settings"]) for a in self.adapters.values() if a.installation.harness != "codex"]
        setup({"codex": self.adapters["codex"]}, self.state, {"harnesses": {"claude": {"enabled": False}}}, uninstall=True, no_cron=True)
        for path in paths:
            self.assertNotIn("agent_session_sync", path.read_text(encoding="utf-8"))
            self.assertNotIn("agent-session-sync.py", path.read_text(encoding="utf-8"))

    def test_reinstall_retires_removed_profile_hooks_and_keeps_cleanup_metadata(self):
        work = Muse(Installation("muse", "work", str(self.base / "work-data"), sys.executable), {"settings": str(self.base / "work-settings.json")})
        profile = {"harness": "muse", "name": "work", "home": str(work.home), "settings": work.options["settings"]}
        setup(dict(self.adapters, **{"muse@work": work}), self.state, {"profiles": [profile]}, no_cron=True)
        setup(self.adapters, self.state, {}, no_cron=True)
        self.assertNotIn("agent-session-sync.py", Path(work.options["settings"]).read_text(encoding="utf-8"))
        saved = load_config(self.state / "automation-config.json")
        self.assertTrue(any(r["profile"] == "work" for r in saved["installed_hooks"]))

    def test_settings_symlinks_remain_symlinks(self):
        adapter = self.adapters["claude"]
        actual = self.base / "dotfiles/claude.json"
        actual.parent.mkdir()
        actual.write_bytes(json_bytes({"unrelated": 42}))
        alias = Path(adapter.options["settings"])
        alias.parent.mkdir(parents=True, exist_ok=True)
        try:
            alias.symlink_to(actual)
        except OSError:
            self.skipTest("symlinks unavailable")
        setup({"claude": adapter}, self.state, {}, no_cron=True)
        self.assertTrue(alias.is_symlink())
        self.assertEqual(json.loads(actual.read_text(encoding="utf-8"))["unrelated"], 42)
        setup({}, self.state, {}, uninstall=True, no_cron=True)
        self.assertTrue(alias.is_symlink())
        self.assertEqual(json.loads(actual.read_text(encoding="utf-8")), {"unrelated": 42})

    def test_config_relative_roots_are_independent_of_runtime_cwd(self):
        folder = self.base / "configuration"
        folder.mkdir()
        path = folder / "config.json"
        path.write_bytes(json_bytes({"harnesses": {"muse": {"home": "data/muse", "settings": "muse.json", "executable": "bin/muse"}},
                                    "routes": [{"from": "muse", "to": "codex", "project": "project"}]}))
        loaded = load_config(path)
        # Data roots resolve (macOS /var -> /private/var, Windows short names); executables keep links (#40).
        self.assertEqual(loaded["harnesses"]["muse"]["home"], resolved_workspace(str(folder / "data/muse")))
        self.assertEqual(loaded["harnesses"]["muse"]["settings"], resolved_workspace(str(folder / "muse.json")))
        self.assertEqual(loaded["harnesses"]["muse"]["executable"], os.path.join(resolved_workspace(str(folder)), "bin", "muse"))
        self.assertEqual(loaded["routes"][0]["project"], resolved_workspace(str(folder / "project")))

    def test_purge_refuses_live_session_and_memory_writers(self):
        marker = self.state / "sessions.sqlite3"
        self.state.mkdir()
        marker.write_bytes(b"active database")
        with single_flight(self.state):
            with self.assertRaises(SyncError):
                setup(self.adapters, self.state, {}, uninstall=True, purge=True, no_cron=True, no_hooks=True)
        self.assertEqual(marker.read_bytes(), b"active database")
        lock = memory_sync.acquire_lock(str(self.state / "memory.lock"))
        try:
            with self.assertRaises(SyncError):
                setup(self.adapters, self.state, {}, uninstall=True, purge=True, memories=True, no_cron=True, no_hooks=True)
        finally:
            lock.close()
        self.assertEqual(marker.read_bytes(), b"active database")

    def test_partial_purge_keeps_stable_locks_and_automation_configuration(self):
        setup(self.adapters, self.state, {}, no_cron=True)
        config = (self.state / "automation-config.json").read_bytes()
        setup(self.adapters, self.state, {}, uninstall=True, purge=True, no_cron=True, no_hooks=True)
        self.assertEqual((self.state / "automation-config.json").read_bytes(), config)
        self.assertTrue((self.state / "lock").exists())
