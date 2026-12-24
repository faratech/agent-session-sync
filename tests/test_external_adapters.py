import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import json
import os
import sys
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from test_review_round import CliWorkspace
from agent_session_sync import engine as engine_module
from agent_session_sync.adapters import CommandAdapter, FileAdapter, SessionRef, get_adapters
from agent_session_sync.discovery import Installation
from agent_session_sync.engine import Engine
from agent_session_sync.model import Event, Session

SERVER = '''import json, sys, time
from pathlib import Path
request, data = json.load(sys.stdin), json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
Path(sys.argv[1] + ".log").open("a").write(request["operation"] + "\\n")
if request["operation"] == "list":
    answer = {"sessions": [{"native_id": name, "path": "remote://" + name} for name in data["sessions"]]}
else:
    time.sleep(data.get("read_seconds", 0))
    answer = {"session": data["sessions"][request["native_id"]]}
print(json.dumps(dict(answer, protocol_version=1)))
'''


def ago(**delta):
    return (datetime.now(timezone.utc) - timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


class ExternalWorkspace(CliWorkspace):
    def remote(self, sessions, **options):
        """An executable adapter whose sessions are identifiers, not files."""
        server, data = self.base / "server.py", self.base / "remote.json"
        server.write_text(SERVER, encoding="utf-8")
        documents = {name: Session("remote", name, str(self.project), [Event("u", "user", "Task " + name, timestamp=at)]).document()
                     for name, at in sessions.items()}
        data.write_text(json.dumps({"sessions": documents, "read_seconds": options.pop("read_seconds", 0)}), encoding="utf-8")
        self.requests = Path(str(data) + ".log")
        return dict({"command": [sys.executable, str(server), str(data)], "launch": ["remote", "{context}"]}, **options)

    def engine_with(self, adapters=None, **config):
        engine = Engine(adapters or self.adapters, self.state, False, dict({"auto_handoff_max_age_hours": None}, **config))
        self.addCleanup(engine.close)
        return engine


class RemoteSessionAge(ExternalWorkspace):
    def test_the_window_applies_to_the_sessions_own_time(self):
        """#172"""
        options = self.remote({"old": ago(days=90), "new": ago(days=1), "undated": ""})
        engine = self.engine_with(get_adapters([], {"adapters": {"remote": options}}))
        self.assertEqual(({s.native_id for s in engine.scan(days=30)}, engine.errors), ({"new", "undated"}, []))
        self.assertEqual({s.native_id for s in engine.scan(days=None)}, {"old", "new", "undated"})
        self.assertEqual(engine.select("old").native_id, "old")
        self.assertEqual(engine.errors, [])


class FailingPlugins(ExternalWorkspace):
    """#173: a plugin's failure is reported and the other harnesses still sync."""

    def entry(self, name, load):
        return types.SimpleNamespace(name=name, load=lambda: load)

    def test_a_plugin_that_does_not_load_is_left_out(self):
        def broken(config):
            raise RuntimeError("no such service")
        entries = mock.Mock(select=lambda group: [self.entry("broken", broken)])
        with mock.patch("importlib.metadata.entry_points", return_value=entries):
            errors = []
            adapters = get_adapters(self.installations, {"plugins": ["broken", "absent"]}, errors)
            with self.assertRaises(RuntimeError):
                get_adapters(self.installations, {"plugins": ["broken"]})
            self.write_config({"plugins": ["broken"]})
            status, _, printed = self.cli("sync", "--days", "100000")
        self.assertEqual(set(adapters), set(self.adapters))
        self.assertEqual(errors, ["plugin broken not loaded: RuntimeError: no such service", "plugin absent is enabled but not installed"])
        self.assertEqual(status, 1)
        self.assertIn("no such service", printed)
        self.assertTrue(any((self.state / "handoffs").iterdir()), "the built-in harnesses were synced")

    def test_a_plugin_whose_factory_returns_nothing_is_left_out(self):
        entries = mock.Mock(select=lambda group: [self.entry("empty", lambda config: None)])
        with mock.patch("importlib.metadata.entry_points", return_value=entries):
            errors = []
            self.assertEqual(set(get_adapters(self.installations, {"plugins": ["empty"]}, errors)), set(self.adapters))
        self.assertEqual(errors, ["plugin empty not loaded: SyncError: its factory returned no adapter"])

    def test_a_missing_plugin_fails_a_sync_and_is_named_beside_other_output(self):
        self.write_config({"plugins": ["absent"]})
        entries = mock.Mock(select=lambda group: [])
        with mock.patch("importlib.metadata.entry_points", return_value=entries):
            status, output, printed = self.cli("list", "--days", "100000", "--json")
            self.assertEqual((status, len(json.loads(output))), (0, len(self.adapters)))
            self.assertIn("plugin absent is enabled but not installed", printed)
            status, output, _ = self.cli("sync", "--days", "100000", "--json")
        self.assertEqual(status, 1)
        self.assertIn("plugin absent is enabled but not installed", json.loads(output)["errors"])

    def test_a_plugin_that_cannot_launch_fails_only_its_own_handoffs(self):
        class Plugin(FileAdapter):
            def launch(self, context_path):
                raise RuntimeError("no launcher")
        plugin = Plugin(Installation("plugin", "default", "", "plugin", history_exists=True), {})
        engine = self.engine_with(dict({"plugin": plugin}, **self.adapters))
        done = engine.sync(source="codex", days=None)
        self.assertEqual({item["destination"] for item in done}, set(self.adapters) - {"codex"})
        self.assertEqual(len(engine.errors), 1, engine.errors)
        self.assertIn("RuntimeError: no launcher", engine.errors[0])

    def test_a_plugin_that_fails_while_scanning_does_not_stop_the_scan(self):
        class Plugin(FileAdapter):
            def discover(self):
                if self.options.get("fail") == "discover":
                    raise RuntimeError("cannot list")
                if self.options.get("fail") == "shape":
                    yield {"native_id": "one", "path": "remote://one"}
                yield SessionRef("one", "remote://one")

            def read(self, ref):
                raise RuntimeError("cannot read")
        for fail, options in (("cannot list", {"fail": "discover"}), ("SessionRef", {"fail": "shape"}), ("cannot read", {}), ("TypeError", {"callback": object()})):
            with self.subTest(fail=fail):
                plugin = Plugin(Installation("plugin", "default", str(self.base)), options)
                engine = self.engine_with(dict({"plugin": plugin}, **self.adapters))
                sessions = engine.scan(days=None)
                self.assertEqual({s.harness for s in sessions}, set(self.adapters))
                self.assertEqual(len(engine.errors), 1, engine.errors)
                self.assertIn(fail, engine.errors[0])


class LaunchOnlyAdapter(ExternalWorkspace):
    def test_it_reads_nothing_and_is_still_a_destination(self):
        """#174"""
        folder = self.base / "elsewhere"
        folder.mkdir()
        (folder / "package.json").write_text("{}", encoding="utf-8")
        before = os.getcwd()
        os.chdir(str(folder))
        try:
            adapters = get_adapters(self.installations, {"adapters": {"editor": {"launch": ["editor", "{context}"]}}})
            engine = self.engine_with(adapters)
            self.assertEqual(list(adapters["editor"].discover()), [])
            engine.sync(source="codex", days=None)
            self.assertEqual(engine.errors, [])
        finally:
            os.chdir(before)
        rows = engine.store.db.execute("SELECT count(*) FROM transfers WHERE destination='editor'").fetchone()[0]
        self.assertEqual(rows, 1)


class InjectionDeadline(ExternalWorkspace):
    """#176: a start hook does not wait long for external adapters."""

    def test_slow_reads_share_one_deadline_and_other_harnesses_are_still_offered(self):
        sessions = {"s{}".format(n): ago(minutes=n + 1) for n in range(6)}
        adapters = dict(self.adapters, **get_adapters([], {"adapters": {"remote": self.remote(sessions, read_seconds=30)}}))
        engine = self.engine_with(adapters)
        with mock.patch.object(engine_module, "INJECTION_ADAPTER_SECONDS", 1.5):
            started = time.monotonic()
            item = engine.incoming("muse", str(self.project))
            took = time.monotonic() - started
        self.assertLess(took, 15)
        self.assertIsNotNone(item)
        self.assertIn(item["source_key"].split(":")[0], ("codex", "claude", "agy", "copilot"))
        self.assertTrue(any("remote" in error for error in engine.errors))
        self.assertIsNone(adapters["remote"].deadline, "later requests use the configured timeout again")

    def test_a_sync_keeps_the_configured_timeout(self):
        adapter = CommandAdapter(Installation("remote", "default", ""), self.remote({"one": ago(hours=1)}, timeout=77))
        with mock.patch("agent_session_sync.adapters.subprocess.run", side_effect=OSError("stop")) as run:
            for deadline, expected in ((None, 77), (time.monotonic() + 1000, 77), (time.monotonic() + 5, 5)):
                adapter.deadline = deadline
                with self.assertRaises(Exception):
                    adapter.request("list")
                self.assertAlmostEqual(run.call_args[1]["timeout"], expected, delta=1)


if __name__ == "__main__":
    unittest.main()
