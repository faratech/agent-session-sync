"""Imports in Codex's thread list, and the removal of those that sync leaves out now."""
import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import contextlib
import io
import json
import os
import shutil
import sqlite3
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from test_automatic_sync import RUN, AutomaticWorkspace
from test_review_round2 import compress
from test_sync import IDS
from agent_session_sync import cleanup, cli, codex_app
from agent_session_sync.adapters import HOST_STARTED, SessionRef
from agent_session_sync.io import SyncError
from agent_session_sync.prune import native_copies
from agent_session_sync.store import single_flight

CHILD = "aaaaaaaa-0000-4000-8000-000000000164"

# What `codex app-server` does with the messages this tool sends, and what else it may do.
SERVER = r'''
import json, os, sqlite3, sys, time
from pathlib import Path
home = Path(os.environ["CODEX_HOME"])
def log(entry):
    with open(str(home / "calls.jsonl"), "a") as stream:
        stream.write(json.dumps(entry) + "\n")
log(["start"] + sys.argv[1:])
behaviour = json.loads((home / "behaviour.json").read_text()) if (home / "behaviour.json").exists() else {}
def delete(sid):
    for path in list(home.glob("sessions/**/*" + sid + "*")):
        path.unlink()
if "app-server" not in sys.argv:
    delete(sys.argv[-1])
    sys.exit(0)
if behaviour.get("start") == "fail":
    sys.exit(1)
for line in sys.stdin:
    message = json.loads(line)
    method, sid = message["method"], message.get("params", {}).get("threadId")
    log([method, sid])
    if "id" not in message:
        continue
    act = behaviour.get(sid) or behaviour.get(method)
    print("not json")
    print(json.dumps({"method": "some/event", "params": {}}))
    print(json.dumps({"id": message["id"], "method": "some/request", "params": {}}))
    if act == "die":
        sys.exit(1)
    while act == "flood":
        sys.stdout.write(json.dumps({"id": 0, "result": "x" * 1000}) + "\n")
    while act == "one line":
        sys.stdout.write("x" * 100000)
    if act == "hang":
        sys.stdout.flush()
        time.sleep(30)
    if act in ("refuse", "active"):
        text = "no" if act == "refuse" else "thread already has an active writer"
        print(json.dumps({"id": message["id"], "error": {"code": -32600, "message": text}}))
    else:
        if method == "thread/read":
            db = sqlite3.connect(str(home / "state_5.sqlite"))
            db.execute("INSERT OR IGNORE INTO threads (id) VALUES (?)", (sid,))
            db.commit()
            db.close()
        if method == "thread/delete":
            delete(sid)
        print(json.dumps({"id": message["id"], "result": {}}))
    sys.stdout.flush()
'''


class CodexServer(AutomaticWorkspace):
    def setUp(self):
        super().setUp()
        self.home = self.adapters["codex"].home
        script = self.base / "server.py"
        script.write_text(SERVER, encoding="utf-8")
        if os.name == "nt":
            self.codex = self.base / "codex.cmd"
            self.codex.write_text('@"{}" "{}" %*\n'.format(sys.executable, script), encoding="utf-8")
        else:
            self.codex = self.base / "codex-stub"
            self.codex.write_text('#!/bin/sh\nexec "{}" "{}" "$@"\n'.format(sys.executable, script), encoding="utf-8")
            self.codex.chmod(0o755)
        self.adapters["codex"].installation.executable = str(self.codex)
        self.write_config({})
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["harnesses"]["codex"]["executable"] = str(self.codex)
        self.config.write_text(json.dumps(config), encoding="utf-8")

    def configure(self, **options):
        """Set options of the configuration file besides its harnesses."""
        harnesses = json.loads(self.config.read_text(encoding="utf-8"))["harnesses"]
        self.config.write_text(json.dumps(dict(options, harnesses=harnesses)), encoding="utf-8")

    def index(self):
        """Give Codex a thread database, as its first start does."""
        with contextlib.closing(sqlite3.connect(str(self.home / "state_5.sqlite"))) as db:
            db.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, rollout_path TEXT, archived INTEGER)")
            db.commit()

    def listed(self):
        with contextlib.closing(sqlite3.connect(str(self.home / "state_5.sqlite"))) as db:
            return {row[0] for row in db.execute("SELECT id FROM threads")}

    def calls(self, kind=None):
        path = self.home / "calls.jsonl"
        calls = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [call for call in calls if kind in (None, call[0])]

    def behave(self, **behaviour):
        (self.home / "behaviour.json").write_text(json.dumps(behaviour), encoding="utf-8")

    def sync(self, engine, after=0, **options):
        """A sync, and what the command does last (after: seconds from now). Whether that started Codex."""
        engine.codex_imports = {}
        engine.sync(days=None, **options)
        self.assertEqual(engine.errors, [])
        now = time.time() + after
        with mock.patch.object(codex_app.time, "time", return_value=now):
            return codex_app.list_imports(self.state, self.adapters, engine.config, engine.codex_imports, not options)

    def row(self, engine):
        found = engine.store.db.execute("SELECT value FROM metadata WHERE key='codex_listing:codex'").fetchone()
        return json.loads(found[0]) if found else None

    def imports(self, engine, **where):
        rows = [json.loads(row[0]) for row in engine.store.db.execute("SELECT document FROM transfers ORDER BY rowid")]
        return [r for r in rows if r.get("target") and all(r[k] == v for k, v in where.items())]


class Listing(CodexServer):
    """#150: Codex lists only the threads in its own database."""

    def test_new_imports_are_listed_through_one_server(self):
        self.index()
        engine = self.engine()
        self.assertTrue(self.sync(engine))
        wanted = {item["native_id"] for item in self.imports(engine, destination="codex")}
        self.assertEqual(len(wanted), 4)
        self.assertEqual(self.listed(), wanted)
        self.assertEqual(self.calls("start"), [["start", "--disable", "plugins", "app-server"]])
        self.assertEqual([call[0] for call in self.calls()[1:3]], ["initialize", "initialized"])
        self.assertFalse(self.sync(engine))  # idle: Codex is not started

    def test_imports_from_before_are_listed_within_an_hour(self):
        engine = self.engine()
        self.assertFalse(self.sync(engine))  # Codex has no database yet, and lists all by itself when it makes one
        self.index()
        self.assertTrue(self.sync(engine))
        self.assertEqual(len(self.listed()), 4)
        with contextlib.closing(sqlite3.connect(str(self.home / "state_5.sqlite"))) as db:
            db.execute("DELETE FROM threads")  # made anew, for example
            db.commit()
        self.assertFalse(self.sync(engine))
        self.assertTrue(self.sync(engine, codex_app.LIST_INTERVAL_SECONDS))
        self.assertEqual((len(self.listed()), self.calls("thread/delete")), (4, []))

    def talk(self, minutes_ago=0):
        """One more turn in the Claude conversation."""
        self.turns = getattr(self, "turns", 0) + 1
        stamp = datetime.fromtimestamp(time.time() - minutes_ago * 60, timezone.utc).isoformat()
        self.append(self.paths["claude"], {"type": "user", "uuid": "t%d" % self.turns, "sessionId": IDS["claude"], "cwd": str(self.project),
                                           "timestamp": stamp, "message": {"role": "user", "content": "Go on %d." % self.turns}})

    def test_a_conversation_that_goes_on_does_not_fill_the_list(self):
        self.index()
        engine = self.engine()
        self.talk()
        self.sync(engine)
        starts, first = len(self.calls("start")), len(self.listed())
        for minute in range(3, 30, 3):
            self.talk(-minute)
            self.assertFalse(self.sync(engine, minute * 60, project=str(self.project)))
        self.assertEqual((len(self.calls("start")), len(self.listed()), len(self.row(engine)["waiting"])), (starts, first, 1))
        # Its newest revision follows once it pauses, without another import.
        self.assertFalse(self.sync(engine, 29 * 60))
        newest = self.imports(engine, destination="codex", source_key="claude:default:" + IDS["claude"])[-1]["native_id"]
        self.assertTrue(self.sync(engine, 27 * 60 + codex_app.LIST_PAUSE_SECONDS))
        self.assertEqual((len(self.listed()), newest in self.listed(), self.row(engine)["waiting"]), (first + 1, True, {}))

    def test_a_long_conversation_is_listed_again_every_half_hour(self):
        self.index()
        engine = self.engine()
        started = []
        for minute in range(0, 91, 5):
            self.talk(-minute)
            started += [minute] if self.sync(engine, minute * 60, project=str(self.project)) else []
        self.assertEqual(started, [0, 30, 60, 90])

    def test_syncs_of_one_project_hold_up_no_other(self):
        self.index()
        engine = self.engine()
        engine.sync(days=None)
        self.assertEqual(len(self.imports(engine, destination="codex")), 4)
        for hours in range(3):
            self.talk()
            self.sync(engine, hours * 7200, project=str(self.project))
            self.assertEqual(self.row(engine)["checked"], 0)
        self.sync(engine, 3 * 7200)
        self.assertEqual(self.missing(engine), set())

    def missing(self, engine):
        return {entry["id"] for entry in engine.codex_imports["codex"].values()} - codex_app.listed_threads(self.home)

    def test_hooks_alone_list_the_imports_from_before(self):
        """Without cron there is no sync of everything."""
        self.index()
        engine = self.engine()
        engine.sync(days=None)
        self.assertTrue(self.sync(engine, project=str(self.project)))
        self.assertEqual((self.missing(engine), len(self.calls("start"))), (set(), 1))
        self.assertFalse(self.sync(engine, 60, project=str(self.project)))

    def test_a_sync_that_lists_late_does_not_undo_a_newer_one(self):
        self.index()
        engine = self.engine()
        self.talk()
        self.sync(engine)
        first, key = self.listed(), "claude:default:" + IDS["claude"]
        self.talk(-1)
        engine.codex_imports = {}
        engine.sync(days=None)  # it still removes old copies, say, while a hook's sync does its work
        late = engine.codex_imports
        self.talk(-2)
        self.assertFalse(self.sync(engine, 120, project=str(self.project)))
        newest = self.imports(engine, destination="codex", source_key=key)[-1]["native_id"]
        self.assertEqual(list(self.row(engine)["waiting"]), [newest])
        with mock.patch.object(codex_app.time, "time", return_value=time.time() + 130):
            self.assertFalse(codex_app.list_imports(self.state, self.adapters, {}, late, True))
        self.assertEqual(list(self.row(engine)["waiting"]), [newest])
        self.assertTrue(self.sync(engine, 125 + codex_app.LIST_PAUSE_SECONDS))
        self.assertEqual(self.listed() - first, {newest})

    def test_a_handoff_takes_the_place_of_the_revision_that_waits(self):
        self.index()
        engine = self.engine()
        self.talk()
        self.sync(engine)
        first = self.listed()
        self.talk(-1)
        self.assertFalse(self.sync(engine, 60))
        self.assertEqual(len(self.row(engine)["waiting"]), 1)
        self.talk(-2)
        engine.codex_imports = {}
        asked = engine.handoff(self.read("claude"), "codex", explicit=True)
        self.assertTrue(codex_app.list_imports(self.state, self.adapters, {}, engine.codex_imports, False))
        self.sync(engine, 600)
        self.assertEqual(self.listed() - first, {asked["native_id"]})

    @unittest.skipIf(os.name == "nt", "a script that names its interpreter")
    def test_codex_needs_a_program_beside_it_that_cron_does_not_find(self):
        self.index()
        folder = self.base / "npm"
        folder.mkdir()
        (folder / "node-stub").write_text('#!/bin/sh\nshift\nexec "{}" "$@"\n'.format(self.codex), encoding="utf-8")
        (folder / "codex").write_text("#!/usr/bin/env node-stub\n", encoding="utf-8")
        for path in folder.iterdir():
            path.chmod(0o755)
        self.adapters["codex"].installation.executable = str(folder / "codex")
        with mock.patch.dict(os.environ, PATH="/usr/bin:/bin"):
            self.assertTrue(self.sync(self.engine()))
            self.assertEqual(len(self.listed()), 4)
            with mock.patch.object(cli.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
                native_id = sorted(self.listed())[0]
                path = next(self.home.glob("sessions/**/*{}.jsonl".format(native_id)))
                self.assertTrue(cli.codex_delete(self.adapters)("codex", native_id, path))
            self.assertEqual(run.call_args[1]["env"]["PATH"].split(os.pathsep)[0], str(folder))

    def test_only_what_sync_still_hands_off_is_listed(self):
        self.index()
        self.host_run()
        engine = self.engine()
        run = engine.handoff(self.adapters["claude"].read(SessionRef(RUN, str(self.host_run()))), "codex")
        self.sync(engine)
        self.assertEqual(len(self.listed()), 4)
        self.assertNotIn(run["native_id"], self.listed())

    def test_a_thread_codex_does_not_take_holds_up_no_other_and_is_not_tried_forever(self):
        today = int(time.time() // 86400) * 86400 + 86400 - time.time()
        for act in ("refuse", "die"):
            with self.subTest(act):
                self.index()
                engine = self.engine()
                engine.sync(days=None)
                bad = max(self.imports(engine, destination="codex"), key=lambda item: item["updated"])["native_id"]  # asked first
                self.behave(**{bad: act})
                starts = len(self.calls("start"))
                for hour in range(8):
                    self.sync(engine, today + hour * 3600 + 60)
                self.assertEqual(len(self.listed()), 3)
                self.assertEqual(len([c for c in self.calls("thread/read") if c[1] == bad]), codex_app.LIST_TRIES)
                self.assertLessEqual(len(self.calls("start")) - starts, codex_app.LIST_TRIES + 1)
                self.assertTrue(self.sync(engine, today + 86400 + 60))  # the next day it gets another chance
                (self.home / "state_5.sqlite").unlink()
                (self.home / "calls.jsonl").unlink()
                engine.store.db.execute("DELETE FROM metadata WHERE key LIKE 'codex_listing:%'")
                engine.store.db.commit()

    def test_a_codex_that_does_not_start_is_left_alone_for_an_hour(self):
        self.index()
        self.behave(start="fail")
        engine = self.engine()
        self.assertTrue(self.sync(engine))
        for minute in range(2, 60, 7):
            self.talk()
            self.assertFalse(self.sync(engine, minute * 60, project=str(self.project)))
        self.assertEqual(self.row(engine)["tries"], {})  # no thread is to blame
        self.behave()
        self.assertTrue(self.sync(engine, 3601))
        self.assertEqual({i["id"] for i in engine.codex_imports["codex"].values()} - codex_app.listed_threads(self.home), set())

    def test_a_handoff_with_a_note_is_listed_later_when_codex_fails(self):
        self.index()
        self.behave(start="fail")
        self.assertEqual(self.cli("handoff", IDS["muse"], "--to", "codex", "--note", "Mind the tests.")[0], 0)
        self.behave()
        engine = self.engine()
        noted, = self.imports(engine, destination="codex")
        self.assertEqual(self.listed(), set())
        self.sync(engine, 3601)
        self.assertIn(noted["native_id"], self.listed())

    def test_a_busy_or_damaged_state_costs_nothing_but_time(self):
        self.index()
        engine = self.engine()
        self.sync(engine)
        for value in ("{", "[]", "null", '{"waiting": {"a": 1}, "tries": {"b": null}, "checked": 1e999, "until": "x", "day": []}', "[" * 100000):
            with self.subTest(value[:20]):
                engine.store.db.execute("UPDATE metadata SET value=? WHERE key='codex_listing:codex'", (value,))
                engine.store.db.commit()
                self.assertFalse(self.sync(engine))
                self.assertEqual(set(self.row(engine)), {"checked", "until", "day", "tries", "listed", "waiting"})
        engine.store.db.execute("DELETE FROM metadata WHERE key='codex_listing:codex'")
        engine.store.db.commit()
        self.talk()
        with mock.patch.object(codex_app, "listed_threads", return_value=None):  # Codex's database is locked
            self.assertFalse(self.sync(engine))
        self.assertTrue(self.row(engine)["waiting"])
        with contextlib.closing(sqlite3.connect(str(self.state / "sessions.sqlite3"))) as other:
            other.execute("BEGIN IMMEDIATE")
            connect = sqlite3.connect
            with mock.patch.object(codex_app.sqlite3, "connect", lambda *a, **k: connect(*a, **dict(k, timeout=0))):
                self.assertFalse(codex_app.list_imports(self.state, self.adapters, {}, engine.codex_imports, True))
        self.assertTrue(self.sync(engine))
        self.assertFalse(codex_app.list_imports(self.base / "purged", self.adapters, {}, engine.codex_imports, True))
        self.assertFalse((self.base / "purged").exists())

    def test_only_one_process_lists_at_a_time(self):
        self.index()
        engine, original = self.engine(), codex_app.list_threads

        def listing(*args):
            self.assertFalse(codex_app.list_imports(self.state, self.adapters, {}, engine.codex_imports, True))
            return original(*args)
        with mock.patch.object(codex_app, "list_threads", side_effect=listing) as listed:
            self.assertTrue(self.sync(engine))
        self.assertEqual((listed.call_count, len(self.listed())), (1, 4))

    def test_databases_kept_outside_the_codex_home(self):
        elsewhere = self.base / "databases"
        elsewhere.mkdir()
        config, find = self.home / "config.toml", lambda: codex_app.database_folder(self.home, str(self.base / "etc"))
        self.assertEqual(find(), self.home)
        with mock.patch.dict(os.environ, CODEX_SQLITE_HOME=" {} ".format(elsewhere)):
            self.assertEqual(find(), elsewhere)
            for text, expected in (("sqlite_home = 'here' # x\n", self.home / "here"), ('model = "x"\nsqlite_home = "a\\u0062"\n', self.home / "ab"),
                                   ('[profiles.x]\nsqlite_home = "no"\n', elsewhere), ("sqlite_home = [\n", None),
                                   ("sqlite_home = \"~/x\"", Path(os.path.expanduser("~/x"))),
                                   ('notes = """\n[Rules]\n"""\nsqlite_home = "x"\n', self.home / "x"),
                                   ("notes = '''\nsqlite_home = \"x\"\n'''\n", elsewhere),
                                   ('sqlite_home = """x"""\n', self.home / "x")):
                with self.subTest(text):
                    config.write_text(text, encoding="utf-8")
                    self.assertEqual(find(), expected)
        config.write_text("sqlite_home = " + json.dumps(str(elsewhere)), encoding="utf-8")
        self.index()
        self.assertEqual(codex_app.newest_database(self.home, "state_*.sqlite"), None)  # the one left in the home is not in use
        (self.home / "state_5.sqlite").rename(elsewhere / "state_5.sqlite")
        self.assertEqual(codex_app.listed_threads(self.home), set())

    def test_a_server_that_writes_without_end(self):
        for act in ("flood", "one line"):
            with self.subTest(act), mock.patch.object(codex_app, "CALL_SECONDS", 1.5), mock.patch.object(codex_app, "CLOSE_SECONDS", 0.2):
                self.behave(**{"thread/read": act})
                started = time.monotonic()
                self.assertEqual(codex_app.list_threads(str(self.codex), self.home, ["one", "two"]), ({"one": False}, False))
                self.assertLess(time.monotonic() - started, 10)

    @unittest.skipIf(os.name == "nt", "the stand-in is a script there anyway")
    def test_a_server_behind_a_script_ends_with_it(self):
        self.codex.write_text(self.codex.read_text(encoding="utf-8").replace("exec ", "") + "\nexit 0\n", encoding="utf-8")
        self.behave(**{"thread/read": "hang"})
        with mock.patch.object(codex_app, "CALL_SECONDS", 1.5), mock.patch.object(codex_app, "CLOSE_SECONDS", 0.2):
            with codex_app.AppServer(str(self.codex), self.home) as server:
                with self.assertRaises(SyncError):
                    server.call("thread/read", {"threadId": "one"})
        self.assertFalse(server.reader.is_alive())  # it ends with the last process that holds the pipe

    def test_a_server_that_fails_ends_or_hangs_is_given_up(self):
        for behaviour in ({"start": "fail"}, {"initialize": "die"}, {"thread/read": "die"}, {"thread/read": "hang"}, {"initialize": "hang"}):
            processes, popen = [], codex_app.subprocess.Popen

            def start(*args, **options):
                process = popen(*args, **options)
                if "app-server" in args[0]:  # and not what ends it on Windows
                    processes.append(process)
                return process
            with self.subTest(behaviour), mock.patch.object(codex_app, "CALL_SECONDS", 1.5), \
                    mock.patch.object(codex_app, "CLOSE_SECONDS", 0.2), mock.patch.object(codex_app.subprocess, "Popen", start):
                self.behave(**behaviour)
                codex_app.list_threads(str(self.codex), self.home, ["one", "two"])
                self.assertEqual(len(processes), 1)
                self.assertTrue(processes[0].stdout.closed)
                self.assertIsNotNone(processes[0].poll())
        codex_app.list_threads(str(self.base / "missing"), self.home, ["one"])

    def test_when_codex_is_not_started(self):
        self.index()
        dry = self.engine(dry=True)
        self.assertFalse(self.sync(dry))
        self.assertFalse(self.sync(self.engine(config={"list_codex_imports": False})))
        self.adapters["codex"].installation.executable = ""
        engine = self.engine()
        engine.handoff(self.read("muse"), "codex")
        self.assertEqual((engine.codex_imports, self.calls()), ({}, []))

    def test_commands_list_what_they_import_after_the_lock(self):
        self.index()
        original = codex_app.list_threads

        def unlocked(*args):
            with single_flight(self.state):
                return original(*args)
        with mock.patch.object(codex_app, "list_threads", side_effect=unlocked) as listed:
            self.assertEqual(self.cli("handoff", IDS["muse"], "--to", "codex")[0], 0)
            self.assertEqual((listed.call_count, len(self.listed())), (1, 1))
            self.cli("sync", "--days", "9999")  # all but the one whose workspace this configuration does not know
            self.assertEqual((listed.call_count, len(self.listed())), (2, 3))
            with mock.patch.object(cli.subprocess, "call", return_value=0):
                self.assertEqual(self.cli("handoff", IDS["claude"], "--to", "codex", "--note", "x", "--launch")[0], 0)
            self.assertEqual(listed.call_count, 2)  # Codex opens that one itself


class Cleanup(CodexServer):
    """Imports that releases before 2.3.0 made of conversations sync leaves out now."""

    def setUp(self):
        super().setUp()
        self.index()
        self.source = self.host_run()
        logs = self.adapters["agy"].home / "brain" / CHILD / ".system_generated/logs"
        logs.mkdir(parents=True)
        marker = self.adapters["agy"].home / "brain" / IDS["agy"] / ".system_generated/subagents" / (CHILD + ".json")
        marker.parent.mkdir()
        marker.write_text("{}", encoding="utf-8")
        self.child = logs / "transcript_full.jsonl"
        self.child.write_text("".join(json.dumps({"step_index": n, "type": kind, "source": source, "status": "DONE",
                              "created_at": "2026-10-15T10:00:0%dZ" % n, "content": content}) + "\n" for n, (kind, source, content) in
                              enumerate((("SYSTEM_MESSAGE", "SYSTEM", "Review it."), ("PLANNER_RESPONSE", "MODEL", "Reviewed.")))), encoding="utf-8")
        self.live = self.engine()
        self.live.sync(days=None)
        self.kept = {item["target"] for item in self.imports(self.live)}
        run = self.adapters["claude"].read(SessionRef(RUN, str(self.source)))
        self.assertEqual(run.issues, [HOST_STARTED])
        child = self.adapters["agy"].read(SessionRef(CHILD, str(self.child)))
        child.workspace = str(self.project)
        self.items = {"run": self.live.handoff(run, "codex"), "child": self.live.handoff(child, "claude"),
                      "child in codex": self.live.handoff(child, "codex")}
        self.settle()

    def settle(self):
        for item in self.imports(self.live):
            for path in (Path(item["target"]), Path(item["target"] + ".zst"), Path(item["context"]).with_name("manifest.json")):
                if path.exists():
                    os.utime(str(path), (time.time() - 7200,) * 2)

    def present(self):
        return {name for name, item in self.items.items() if os.path.exists(item["target"]) or os.path.exists(item["target"] + ".zst")}

    def clean(self, *options):
        status, output, errors = self.cli("clean-imports", *options)
        self.assertEqual((status, errors), (0, ""))
        for target in self.kept:
            self.assertTrue(os.path.exists(target), target)
        return output

    def test_a_dry_run_lists_the_copies_and_removes_none(self):
        report = json.loads(self.clean("--dry-run", "--json"))
        self.assertEqual(sorted((e["destination"], e["source"], e["reason"]) for e in report["removed"]), [
            ("claude", "agy:default:" + CHILD, "Antigravity subagent"), ("codex", "agy:default:" + CHILD, "Antigravity subagent"),
            ("codex", "claude:default:" + RUN, "started by a program")])
        self.assertEqual({e["path"] for e in report["removed"]}, {item["target"] for item in self.items.values()})
        self.assertEqual((report["kept"], report["bytes_freed"]), ([], sum(e["bytes"] for e in report["removed"])))
        self.assertEqual((self.present(), self.calls()), (set(self.items), []))
        output = self.clean("--dry-run")
        self.assertIn(self.items["run"]["native_id"], output)
        self.assertIn("Would remove 3 unused import(s)", output)

    def test_the_copies_go_through_one_server_without_the_sync_lock(self):
        compress(self.items["child in codex"]["target"])
        self.settle()
        with single_flight(self.state):
            self.assertIn("Removed 3 unused import(s)", self.clean())
        self.assertEqual(self.present(), set())
        self.assertEqual(len(self.calls("start")), 1)
        self.assertEqual({call[1] for call in self.calls("thread/delete")},
                         {self.items["run"]["native_id"], self.items["child in codex"]["native_id"]})
        self.assertIn("Removed 0", self.clean())
        # Sync does not make them again.
        self.live.sync(days=None)
        self.assertEqual((self.present(), self.live.errors), (set(), []))

    def test_codex_delete_takes_over_from_a_server_that_does_not_answer(self):
        written = {name: Path(item["target"]).read_bytes() for name, item in self.items.items()}
        for behaviour in ({"start": "fail"}, {"thread/delete": "die"}, {"thread/delete": "refuse"}):
            with self.subTest(behaviour):
                for name, content in written.items():
                    Path(self.items[name]["target"]).write_bytes(content)
                self.settle()
                self.behave(**behaviour)
                self.assertIn("Removed 3", self.clean())
                self.assertEqual(self.present(), set())
                self.assertIn(["start", "delete", "--force", self.items["run"]["native_id"]], self.calls("start"))
                (self.home / "calls.jsonl").unlink()

    def keeps(self, *names):
        report = json.loads(self.clean("--json"))
        self.assertEqual(self.present(), set(names))
        return report

    def test_a_copy_that_was_continued_or_is_recent_is_kept(self):
        self.append(Path(self.items["child"]["target"]), {"type": "user"})
        os.utime(self.items["child"]["target"], (time.time() - 7200,) * 2)
        os.utime(self.items["run"]["target"])
        report = self.keeps("run", "child")
        self.assertEqual({entry["path"] for entry in report["kept"]}, {self.items[n]["target"] for n in ("run", "child")})

    def test_a_copy_codex_shows_as_used_is_kept(self):
        with contextlib.closing(sqlite3.connect(str(self.home / "state_5.sqlite"))) as db:
            db.execute("INSERT INTO threads VALUES (?, ?, 1)", (self.items["run"]["native_id"], self.items["run"]["target"]))
            db.commit()
        self.keeps("run")

    def test_a_handoff_the_user_asked_for_is_kept(self):
        for field, value in (("explicit", True), ("note", "for later")):
            with self.subTest(field):
                item = dict(self.items["run"], **{field: value})
                self.live.store.db.execute("UPDATE transfers SET document=? WHERE id=?", (json.dumps(item), item["id"]))
                self.live.store.db.commit()
                self.assertIn("run", {n for n, i in self.items.items() if os.path.exists(i["target"])})
                self.clean()
                self.assertTrue(os.path.exists(item["target"]))

    def test_a_source_that_is_gone_or_is_a_conversation_now_keeps_its_copies(self):
        self.child.unlink()
        self.append(self.source, {"type": "user", "uuid": "c", "parentUuid": "b", "sessionId": RUN, "cwd": str(self.project),
                                  "timestamp": "2026-10-15T10:00:00Z", "message": {"role": "user", "content": "Now fix it."}})
        self.assertEqual(self.keeps(*self.items)["kept"], [])

    def test_a_source_that_lost_what_it_held_keeps_its_copies(self):
        whole = self.source.read_bytes()
        first, second = whole.splitlines(True)[:2]
        typed = {"type": "user", "uuid": "t", "parentUuid": "b", "sessionId": RUN, "cwd": str(self.project),
                 "timestamp": "2026-10-15T10:00:01Z", "message": {"role": "user", "content": "Now fix it."}}
        typed = (json.dumps(typed) + "\n").encode("utf-8")
        for name, content in {"empty": b"", "zeroed": b"\0" * len(whole), "only metadata": b'{"type":"last-prompt"}\n',
                              "a record cut short": first + second + typed[:60] + b"\n",
                              "a record joined to the next": first + typed[:60] + second, "a prompt being written": whole + typed[:60],
                              "renamed by the user": whole + b'{"type":"custom-title","customTitle":"Mine"}\n'}.items():
            with self.subTest(name):
                self.source.write_bytes(content)
                self.assertEqual(cleanup.sources_left_out(self.adapters, {"claude:default:" + RUN}), {})
        self.child.write_bytes(b"")
        self.assertEqual(self.keeps(*self.items)["removed"], [])

    def test_a_copy_with_more_than_its_source_shows_is_kept(self):
        """The source was cut at the end of a line, or an older one was put back: no gap shows."""
        lines = {"run": self.source.read_bytes().splitlines()[1], "child in codex": self.child.read_bytes().splitlines()[-1]}
        for name, change in (("run", {"uuid": "more", "parentUuid": "b", "message": {"role": "assistant", "content": [{"type": "text", "text": "One\ntest \u00e9 is slow."}]}}),
                             ("child in codex", {"step_index": 9, "content": "One\ntest \u00e9 is slow."})):
            path, archive = self.source if name == "run" else self.child, Path(self.items[name]["archive"])
            document = json.loads(archive.read_bytes())
            extra = dict(document["events"][-1], text="One\n test \u00e9 is slow.")
            archive.write_text(json.dumps(dict(document, events=document["events"] + [extra])), encoding="utf-8")
            with self.subTest(name):
                self.assertNotIn(self.items[name]["target"], {e["path"] for e in json.loads(self.clean("--dry-run", "--json"))["removed"]})
                self.append(path, dict(json.loads(lines[name]), **change))
                self.assertIn(self.items[name]["target"], {e["path"] for e in json.loads(self.clean("--dry-run", "--json"))["removed"]})

    def test_a_run_that_only_failed_goes_while_its_source_has_the_error(self):
        host, reply = [json.loads(line) for line in self.source.read_bytes().splitlines()[:2]]
        error = "The build is fine."  # what earlier releases imported as the reply
        failed = dict(reply, isApiErrorMessage=True, message={"role": "assistant", "content": [{"type": "text", "text": error}]})
        for name, records, listed in (("lost", [host], []), ("other", [host, dict(failed, message=dict(failed["message"], content="No.")) ], []),
                                      ("kept", [host, failed], [error])):
            with self.subTest(name):
                self.source.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
                self.assertEqual(self.adapters["claude"].read(SessionRef(RUN, str(self.source))).events, [])
                report = json.loads(self.clean("--dry-run", "--json"))
                self.assertEqual([e["title"] for e in report["removed"] if e["source"] == self.items["run"]["source_key"]], listed)

    def test_a_copy_that_holds_a_prompt_the_source_does_not_show_is_kept(self):
        archive = Path(self.items["run"]["archive"])
        document = json.loads(archive.read_bytes())
        for name, change in (("interrupted", {"kind": "user", "text": "[Request interrupted by user]"}), ("typed", {"kind": "user", "text": "Fix it."})):
            with self.subTest(name):
                archive.write_text(json.dumps(dict(document, events=document["events"] + [dict(document["events"][0], **change)])), encoding="utf-8")
                source = cleanup.sources_left_out(self.adapters, {self.items["run"]["source_key"]})[self.items["run"]["source_key"]]
                self.assertEqual(cleanup.noise(self.items["run"], source) is None, name == "typed")
        self.keeps("run")
        archive.unlink()
        self.keeps("run")

    def test_the_configured_destinations_and_profiles_bound_what_goes(self):
        for value, names in ((False, set(self.items)), (["claude"], {"run", "child in codex"})):
            with self.subTest(value):
                self.configure(prune_native_copies=value)
                self.keeps(*names)
        self.configure()
        row = dict(self.items["run"], destination="codex@old")
        self.live.store.db.execute("UPDATE transfers SET destination='codex@old', document=? WHERE id=?", (json.dumps(row), row["id"]))
        self.live.store.db.commit()
        self.keeps("run")

    def test_a_handoff_from_before_they_were_marked_is_kept(self):
        self.live.store.db.execute("UPDATE transfers SET document=? WHERE id=?",
                                   (json.dumps(dict(self.items["run"], renderer_version=3)), self.items["run"]["id"]))
        self.live.store.db.commit()
        self.keeps("run")

    def test_a_handoff_stays_marked_when_a_sync_repeats_it(self):
        session = self.read("muse")
        item = self.live.handoff(session, "codex", explicit=True)
        shutil.rmtree(str(Path(item["context"]).parent))
        self.live.handoff(session, "codex")
        self.assertTrue(self.live.store.transfer(item["id"])["explicit"])
        self.assertTrue(json.loads(Path(item["context"]).with_name("manifest.json").read_bytes())["explicit"])

    def test_prune_keeps_a_handoff_whose_newer_copy_was_cleaned(self):
        self.live.store.db.execute("UPDATE transfers SET document=? WHERE id=?",
                                   (json.dumps(dict(self.items["child"], explicit=True)), self.items["child"]["id"]))
        self.live.store.db.commit()
        self.append(self.child, {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                                 "created_at": "2026-10-15T10:00:02Z", "content": "Once more."})
        child = self.adapters["agy"].read(SessionRef(CHILD, str(self.child)))
        child.workspace = str(self.project)
        newer = self.live.handoff(child, "claude")
        self.settle()
        later = time.time() + 40 * 86400
        superseded = {Path(self.items["child"]["target"])}
        def going():
            return {copy[0] for copy in native_copies(self.live.store, later, ("claude",), later)} & superseded
        self.assertEqual(going(), superseded)
        self.clean()
        self.assertFalse(os.path.exists(newer["target"]))
        self.assertEqual(going(), set())

    def test_a_fork_made_during_the_run_keeps_the_copy_it_continues(self):
        # Either copy can go first; the other one is forked then.
        original, forked = codex_app.delete_thread, []

        def delete(servers, executable, home, native_id, still):
            done = original(servers, executable, home, native_id, still)
            if not forked:
                forked.extend(n for n in ("run", "child in codex") if self.items[n]["native_id"] != native_id)
                folder = self.home / "sessions" / time.strftime("%Y/%m/%d")
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "rollout-2026-12-01T00-00-00-20000000-0000-7000-8000-000000000001.jsonl").write_text(json.dumps(
                    {"type": "session_meta", "payload": {"id": "x", "forked_from_id": self.items[forked[0]]["native_id"]}}) + "\n")
            return done
        with mock.patch.object(codex_app, "delete_thread", delete):
            self.clean()
        self.assertEqual(self.present(), set(forked))

    def test_a_copy_continued_while_codex_starts_or_fails_is_kept(self):
        target = Path(self.items["run"]["target"])
        started = codex_app.AppServer.__init__
        content = {name: Path(item["target"]).read_bytes() for name, item in self.items.items()}

        def slow(server, *args):
            started(server, *args)
            self.append(target, {"type": "event_msg", "payload": {"type": "user_message", "message": "Go on."}})
        call = codex_app.AppServer.call

        def failing(server, method, *args):
            if method == "thread/delete":
                self.append(target, {"type": "event_msg", "payload": {"type": "user_message", "message": "Go on."}})
                raise codex_app.Refused("no")
            return call(server, method, *args)
        for name, patch in (("start", mock.patch.object(codex_app.AppServer, "__init__", slow)),
                            ("refuse", mock.patch.object(codex_app.AppServer, "call", failing))):
            with self.subTest(name), patch:
                for key, raw in content.items():
                    Path(self.items[key]["target"]).write_bytes(raw)
                self.settle()
                self.clean()
                self.assertIn("run", self.present())

    def test_a_thread_that_is_open_in_codex_is_left_alone(self):
        self.behave(**{"thread/delete": "active"})
        self.keeps("run", "child in codex")
        self.assertEqual([call for call in self.calls("start") if "delete" in call], [])

    def test_a_title_the_console_cannot_show_does_not_stop_the_run(self):
        self.source.write_bytes(self.source.read_bytes().replace(b"Reviewed", "Reviewed \U0001f600".encode("utf-8")))
        output = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        with mock.patch.object(sys, "stdout", output):
            self.assertEqual(cli.main(["--state-dir", str(self.state), "--config", str(self.config), "clean-imports"]), 0)
        self.assertEqual(self.present(), set())

    def test_everything_is_checked_again_before_each_removal(self):
        original, checks = cleanup.unchanged_since, []

        def change(name):
            if name == "source":
                self.source.write_bytes(self.source.read_bytes() + b"\n")
            elif name == "copy":
                self.append(Path(self.items["run"]["target"]), {"type": "event_msg", "payload": {"type": "user_message", "message": "Go on."}})
            else:
                self.live.store.db.execute("UPDATE transfers SET document=? WHERE id=?",
                                           (json.dumps(dict(self.items["run"], explicit=True)), self.items["run"]["id"]))
                self.live.store.db.commit()
        for name in ("source", "copy", "ledger"):
            with self.subTest(name):
                target = Path(self.items["run"]["target"])
                content, source, stat = target.read_bytes(), self.source.read_bytes(), target.stat()

                def changed(directory, item, *args, name=name):
                    if item["id"] == self.items["run"]["id"]:
                        change(name)
                        checks.append(name)
                    return original(directory, item, *args)
                with mock.patch.object(cleanup, "unchanged_since", side_effect=changed):
                    self.clean()
                self.assertTrue(target.exists())
                target.write_bytes(content)
                os.utime(str(target), ns=(stat.st_atime_ns, stat.st_mtime_ns))
                self.source.write_bytes(source)
        self.assertEqual(checks, ["source", "copy", "ledger"])

    def test_a_large_transcript_without_a_host_mark_is_not_parsed(self):
        with mock.patch.object(cleanup, "SMALL", 1), mock.patch.object(cleanup, "HOST_MARK", cleanup.re.compile(b"absent")), \
                mock.patch.object(self.adapters["claude"], "read", side_effect=AssertionError("parsed")):
            self.assertIsNone(cleanup.left_out(self.adapters["claude"], SessionRef(RUN, str(self.source))))
        with mock.patch.object(cleanup, "SMALL", 1):
            self.assertEqual(cleanup.left_out(self.adapters["claude"], SessionRef(RUN, str(self.source)))[0], "started by a program")


if __name__ == "__main__":
    unittest.main()
