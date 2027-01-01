import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from test_review_round import CliWorkspace
from test_sync import IDS, Workspace
from agent_session_sync import cli, discovery, prune
from agent_session_sync import engine as engine_module
from agent_session_sync import store as store_module
from agent_session_sync.io import normalized_workspace
from agent_session_sync.model import Session, instant
from agent_session_sync.store import Store


class LargeSourceInterval(Workspace):
    """#208: a pause of a few minutes does not end the snapshot limit of a large session."""

    def written(self, seconds_ago):
        stamp = time.time() - seconds_ago
        os.utime(self.paths["codex"], (stamp, stamp))

    def grow(self, text):
        self.append(self.paths["codex"], {"type": "response_item", "payload": {
            "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}})

    def synced(self, engine):
        """Whether a scheduled sync read the transcript."""
        adapter = self.adapters["codex"]
        with mock.patch.object(adapter, "read", wraps=adapter.read) as read:
            engine.sync(source="codex", days=None)
        return bool(read.call_count)

    def test_the_interval_holds_through_pauses_and_ends_once_the_session_is_quiet(self):
        engine = self.engine()
        with mock.patch.object(engine_module, "HOT_BYTES", 1):
            self.assertTrue(self.synced(engine))
            for pause in (1, engine_module.HOT_SECONDS + 1, engine_module.QUIET_SECONDS - 60):
                with self.subTest(pause=pause):
                    self.grow("Working, {}.".format(pause))
                    self.written(pause)
                    self.assertFalse(self.synced(engine))
                    self.assertTrue(any(source == "codex" for source, _, _ in engine.deferred_sources))
            self.written(engine_module.QUIET_SECONDS + 60)
            engine.store.db.execute("DELETE FROM metadata WHERE key LIKE 'considered:%'")
            engine.store.db.commit()
            self.assertTrue(self.synced(engine), "the finished session is handed off")
            self.grow("Back at work.")
            self.assertFalse(self.synced(engine), "that pass counts too")

    def test_small_sessions_are_never_deferred(self):
        engine = self.engine()
        self.assertTrue(self.synced(engine))
        self.grow("Working.")
        self.assertTrue(self.synced(engine))


class VersionProbes(CliWorkspace):
    """#181: only the commands that show versions run `--version`."""

    def run_main(self, *argv, path="/usr/bin", payload=None):
        stdin = types.SimpleNamespace(read=lambda *a: json.dumps(payload or {}), isatty=lambda: False)
        with mock.patch.dict(os.environ, {"PATH": path}), mock.patch("sys.stdin", stdin), \
                mock.patch.object(discovery.subprocess, "run", side_effect=self.probe), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return cli.main(["--state-dir", str(self.state), "--config", str(self.config)] + list(argv))

    def probe(self, command, **options):
        self.probes.append(command)
        return subprocess.CompletedProcess(command, 0, "fixture 1.0\n", "")

    def test_hooks_and_syncs_under_changing_paths_probe_nothing(self):
        self.probes = []
        for path in ("/usr/bin", "/usr/local/bin:/usr/bin", "/usr/bin"):
            self.run_main("sync", "--quiet", path=path)
            self.run_main("list", path=path)
        self.assertEqual(self.probes, [])
        self.assertFalse((self.state / "discovery.json").exists())
        self.run_main("doctor", "--json")
        self.assertEqual({tuple(command[1:]) for command in self.probes}, {("--version",)})
        count = len(self.probes)
        self.run_main("doctor", "--json")
        self.assertEqual(len(self.probes), count, "doctor reuses its probes")
        self.run_main("sync", "--quiet", "--refresh")
        self.assertGreater(len(self.probes), count)


class IndexOpen(Workspace):
    def test_opening_an_unchanged_index_writes_nothing(self):
        """#182"""
        Store(self.state).close()
        index = self.state / "sessions.sqlite3"
        before = index.read_bytes()
        store = Store(self.state)
        self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], 3)
        store.close()
        self.assertEqual(index.read_bytes(), before)  # the header counts every write transaction


class PointersAreReadOncePerSync(Workspace):
    """#183: one sync reads an inbox pointer and resolves a workspace once, with the same outcome."""

    def setUp(self):
        super().setUp()
        self.live = self.engine()
        self.live.sync(days=None)
        self.assertEqual(self.live.sync(days=None), [])
        self.pointers = {name: self.live.inbox_path(name, str(self.project)) for name in self.adapters}

    def checked_sync(self):
        """A sync in which every Engine.complete is also asked with nothing remembered."""
        engine, original, answers = self.live, self.live.complete, []

        def complete(item):
            remembered, held = original(item), (engine.spellings, engine.pointers)
            self.assertIsNotNone(engine.pointers)
            engine.spellings = engine.pointers = None
            try:
                self.assertEqual(remembered, original(item), item and item["destination"])
            finally:
                engine.spellings, engine.pointers = held
            answers.append(remembered)
            return remembered
        with mock.patch.object(engine, "complete", complete):
            results = engine.sync(days=None)
        self.assertEqual(engine.errors, [])
        return results, answers

    def test_an_idle_sync_reads_each_pointer_and_resolves_each_workspace_once(self):
        read, resolved, read_text = [], [], Path.read_text

        def reading(path, *args, **kwargs):
            read.extend([str(path)] if path.name == "latest.json" else [])
            return read_text(path, *args, **kwargs)

        def resolving(value):
            resolved.append(value)
            return normalized_workspace(value)
        self.live.config["routes"] = [{"from": source, "to": target, "project": str(self.project)}
                                      for source in self.adapters for target in self.adapters]
        with mock.patch.object(Path, "read_text", reading), mock.patch.object(engine_module, "normalized_workspace", resolving):
            self.assertEqual(self.live.sync(days=None), [])
        self.assertEqual(sorted(read), sorted(map(str, self.pointers.values())))
        self.assertEqual(len(resolved), len(set(resolved)), resolved)

    def test_a_missing_damaged_or_old_pointer_is_written_again_as_before(self):
        good = json.loads(self.pointers["codex"].read_text(encoding="utf-8"))
        cases = {"missing": None, "damaged": b"{", "not an object": b"[]", "no date": b"{}", "date of another type": b'{"updated": 5}',
                 "invalid date": b'{"updated": "yesterday"}', "old": json.dumps(dict(good, updated="2020-01-01T00:00:00Z")).encode("utf-8"),
                 "context gone": json.dumps(dict(good, context=str(self.base / "gone" / "context.md"))).encode("utf-8")}
        for name, content in cases.items():
            for destination in ("codex", "muse"):
                with self.subTest(name, destination=destination):
                    self.pointers[destination].unlink()
                    if content is not None:
                        self.pointers[destination].write_bytes(content.replace(good["id"].encode("ascii"), self.newest(destination)["id"].encode("ascii")))
                    results, answers = self.checked_sync()
                    # The newest conversation's handoff writes the pointer, which then serves the older ones.
                    self.assertEqual([item["destination"] for item in results], [destination])
                    self.assertEqual(answers.count(False), 1)
                    self.assertEqual(self.live.sync(days=None), [])

    def newest(self, destination):
        return max((json.loads(row[0]) for row in self.live.store.db.execute("SELECT document FROM transfers WHERE destination=?", (destination,))),
                   key=lambda item: instant(item["updated"]))

    def test_a_handoff_in_the_same_sync_is_seen(self):
        self.append(self.paths["codex"], {"timestamp": "2026-10-16T12:00:00Z", "type": "response_item", "payload": {
            "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "New result."}]}})
        results, _ = self.checked_sync()
        self.assertEqual({item["destination"] for item in results}, set(self.adapters) - {"codex"})
        self.assertEqual(self.checked_sync()[0], [])

    def test_a_moved_state_directory_renews_the_pointers(self):
        self.live.close()
        moved = self.base / "moved state"
        self.state.rename(moved)
        self.state = moved
        self.live = self.engine()
        self.assertTrue(self.checked_sync()[0])
        self.assertEqual(self.checked_sync()[0], [])

    def test_nothing_is_remembered_between_syncs(self):
        item, pointer = self.newest("muse"), self.pointers["muse"]
        self.assertTrue(self.live.complete(item))
        content = pointer.read_bytes()
        pointer.unlink()  # another process
        self.assertFalse(self.live.complete(item))
        pointer.write_bytes(content)
        self.assertTrue(self.live.complete(item))
        with mock.patch.object(self.live, "scan", side_effect=sqlite3.OperationalError("disk I/O error")), self.assertRaises(sqlite3.Error):
            self.live.sync(days=None)
        pointer.unlink()
        self.assertFalse(self.live.complete(item), "a sync that failed leaves nothing behind either")


class IdleScan(Workspace):
    """What a sync asks of the index and the disk about sources that did not change."""

    def rollout(self, name, sid):
        """Another Codex rollout holding the fixture's conversation as session sid."""
        path = self.paths["codex"].with_name(name)
        path.write_text(self.paths["codex"].read_text(encoding="utf-8").replace(IDS["codex"], sid), encoding="utf-8")
        return path

    def settled(self):
        engine = self.engine()
        engine.sync(days=None)
        self.assertEqual(engine.sync(days=None), [])
        return engine

    def test_queries_and_stats_do_not_add_up_with_the_sources(self):
        engine, counts = self.settled(), []
        for round_ in range(2):
            statements, checked, stat = [], [], os.stat

            def counting(path, *args, **kwargs):
                checked.append(str(path))
                return stat(path, *args, **kwargs)
            engine.store.db.set_trace_callback(statements.append)
            with mock.patch.object(engine_module.os, "stat", counting):
                found = engine.scan(days=None, _summary_sources={})
            engine.store.db.set_trace_callback(None)
            self.assertEqual(engine.errors, [])
            counts.append((len(found), len(statements)))
            sources = [str(path) for path in self.base.glob("codex/sessions/**/*.jsonl")]
            self.assertEqual([checked.count(path) for path in sources], [1] * len(sources))
            for digit in "abcd":
                sid = digit + IDS["codex"][1:]
                self.rollout("rollout-2026-10-15T11-00-00-" + sid + ".jsonl", sid)
            engine.sync(days=None)
            engine.sync(days=None)
        self.assertGreater(counts[1][0], counts[0][0])
        self.assertEqual(counts[1][1], counts[0][1])

    def test_conversations_that_are_gone_cost_a_sync_nothing(self):
        """Prune keeps the rows of a conversation deleted with its directory: it may be on an unmounted disk."""
        muse, sids = self.paths["muse"], [digit + IDS["muse"][1:] for digit in "abcdef"]
        for sid in sids:
            path = muse.parent.parent / sid / muse.name
            path.parent.mkdir()
            path.write_text(muse.read_text(encoding="utf-8").replace(IDS["muse"], sid), encoding="utf-8")
        engine = self.engine(config={"routes": []})  # nothing is handed off: each row is one the scan asked for
        read, listed = [], sorted(path.name for path in muse.parent.parent.iterdir())

        def scanned():
            engine.sync(days=None)
            engine.store.db.commit()
            del read[:]
            engine.store.db.row_factory = lambda cursor, row: read.append(row) or sqlite3.Row(cursor, row)
            try:
                engine.scan(days=None, _summary_sources={})
            finally:
                engine.store.db.row_factory = sqlite3.Row
            self.assertEqual(engine.errors, [])
            return [sid for sid in listed if any(sid in str(value) for row in read for value in row)]
        self.assertEqual(scanned(), listed)
        with engine.store.db:
            engine.store.db.executemany("INSERT INTO metadata VALUES (?, 'transfer')", [("binding:muse:" + sid,) for sid in sids[:2]])
            engine.store.db.executemany("INSERT INTO sync_skips VALUES (?, 'gone', '[]')", [("muse:default:" + sid,) for sid in sids[2:4]])
        for sid in sids:
            shutil.rmtree(str(muse.parent.parent / sid))
        self.assertEqual(prune.forget_missing(engine.store), 0)
        self.assertEqual(engine.store.db.execute("SELECT count(*) FROM sync_summaries WHERE key LIKE 'muse:%'").fetchone()[0], len(listed))
        self.assertEqual(scanned(), [IDS["muse"]])

    def test_records_are_found_for_every_source_however_many_are_listed(self):
        """SQLite limits the values of one statement, and refuses a name that is not valid Unicode."""
        store = Store(self.state)
        self.addCleanup(store.close)
        sources = {"muse:default:" + str(n): "binding:muse:" + str(n) for n in range(2 * store_module.KEYS_PER_QUERY + 1)}
        sources["muse:default:\udcff"] = "binding:muse:\udcff"
        keys = list(sources)[:-1]
        store.save_sync_summaries([(key, "path " + key, "[1]", "workspace", "updated", "revision") for key in keys[::2] + ["muse:default:gone"]])
        store.save_sync_skips([(key, "path " + key, [1]) for key in keys[1::2] + ["muse:default:gone"]])
        with store.db:
            store.db.executemany("INSERT INTO metadata VALUES (?, 'transfer')", [(sources[key],) for key in keys[::3]] + [("binding:muse:gone",)])
        summaries, skips, bindings = store.sync_records(sources)
        self.assertEqual(summaries, {key: ("path " + key, "[1]", "workspace", "updated", "revision") for key in keys[::2]})
        self.assertEqual(skips, {key: ("path " + key, "[1]") for key in keys[1::2]})
        self.assertEqual(bindings, {sources[key] for key in keys[::3]})
        self.assertEqual(store.sync_records({}), ({}, {}, set()))

    @unittest.skipUnless(sys.platform.startswith("linux"), "a file name that is not valid Unicode")
    def test_a_name_that_is_not_unicode_leaves_the_other_sources_alone(self):
        muse = self.paths["muse"]
        odd = muse.parent.parent / os.fsdecode(b"\xff")
        odd.mkdir()
        (odd / muse.name).write_bytes(muse.read_bytes())
        engine, adapter = self.engine(), self.adapters["muse"]
        self.assertTrue(engine.sync(days=None))
        self.assertEqual(len(engine.errors), 1, engine.errors)
        with mock.patch.object(adapter, "read", wraps=adapter.read) as read:
            self.assertEqual(engine.sync(days=None), [])
        self.assertNotIn(str(muse), [call[0][0].path for call in read.call_args_list])

    def test_a_rollout_that_names_another_session_still_drops_its_summary(self):
        """Its parse replaces the one of that session, whose summary would no longer match the index."""
        renamed = self.rollout("rollout-2026-10-15T09-00-00-9" + IDS["codex"][1:] + ".jsonl", IDS["codex"])
        engine, adapter = self.settled(), self.adapters["codex"]
        for _ in range(2):
            with mock.patch.object(adapter, "read", wraps=adapter.read) as read:
                self.assertEqual(engine.sync(days=None), [])
            self.assertEqual([call[0][0].path for call in read.call_args_list], [str(renamed), str(self.paths["codex"])])


    def test_a_complete_route_costs_one_query_and_one_decoded_transfer(self):
        engine, statements, decoded = self.settled(), [], []

        def loads(value):
            decoded.append(value)
            return original(value)
        original = store_module.loads
        engine.store.db.set_trace_callback(statements.append)
        with mock.patch.object(store_module, "loads", loads), mock.patch.object(engine, "complete", wraps=engine.complete) as complete:
            self.assertEqual(engine.sync(days=None), [])
        routes = complete.call_count
        self.assertGreater(routes, len(self.adapters))
        self.assertEqual(len([sql for sql in statements if "FROM transfers WHERE id" in " ".join(sql.split())]), routes)
        self.assertEqual(len([sql for sql in statements if "ORDER BY rowid" in sql]), 0)
        self.assertEqual(len(decoded), routes)

    def test_a_continued_conversation_is_dated_once(self):
        engine = self.engine()
        engine.sync(days=None)
        target = next(self.base.glob("claude/projects/*/*[!2].jsonl"))
        last = json.loads(target.read_text(encoding="utf-8").splitlines()[-1])
        self.append(target, {"type": "user", "uuid": "continued", "parentUuid": last["uuid"], "cwd": str(self.project),
                             "timestamp": "2026-10-17T11:00:00Z", "message": {"role": "user", "content": "Now add regression tests."}})
        self.assertTrue(engine.sync(days=None))
        dated, updated = [], Session.updated

        def dating(session):
            dated.append(session.key)
            return updated.fget(session)
        with mock.patch.object(Session, "updated", property(dating)):
            self.assertEqual(engine.sync(days=None), [])
        self.assertEqual(len(dated), 1, dated)


class DeletedMeanwhile(Workspace):
    def test_a_transcript_deleted_after_it_was_listed_is_left_out(self):
        """#236: prune deletes Codex copies while other syncs run, and each app its old transcripts."""
        engine, codex, claude = self.engine(), self.adapters["codex"], self.adapters["claude"]
        listed, read = codex.discover, claude.read

        def discover(*args):
            refs = list(listed(*args))
            self.paths["codex"].unlink()
            return refs

        def reading(ref):
            self.paths["claude"].unlink()
            return read(ref)
        with mock.patch.object(codex, "discover", discover), mock.patch.object(claude, "read", reading):
            found = {session.harness for session in engine.scan(days=None)}
        self.assertEqual((found & {"codex", "claude"}, engine.errors), (set(), []))
        self.assertIn("agy", found)

    def test_a_transcript_that_is_there_but_cannot_be_read_is_an_error(self):
        engine, codex = self.engine(), self.adapters["codex"]
        with mock.patch.object(codex, "read", side_effect=FileNotFoundError(2, "No such file or directory", "a part of it")):
            engine.scan(days=None)
        self.assertEqual(len(engine.errors), 1)
        self.assertIn("a part of it", engine.errors[0])


class CompressedTwin(Workspace):
    def test_the_document_is_loaded_only_when_path_stamp_and_size_match(self):
        """#184"""
        store = Store(self.state)
        self.addCleanup(store.close)
        session = self.read("codex")
        plain, inputs = self.paths["codex"], ["parser inputs", []]
        store.remember(session, [1000, 5000] + inputs)
        compressed = plain.with_name(plain.name + ".zst")
        statements = []
        store.db.set_trace_callback(statements.append)

        def twin(path=compressed, size=5000, stamp=(1000, 700)):
            # The magic number and a frame header that declares the content size in four bytes.
            Path(path).write_bytes(b"\x28\xb5\x2f\xfd\xa0" + size.to_bytes(4, "little"))
            del statements[:]
            return store.compressed_twin(session.key, str(path), list(stamp) + inputs)
        for case in ({"path": plain.with_name("another.jsonl.zst")}, {"stamp": (1001, 700)}, {"size": 5001}):
            with self.subTest(case):
                self.assertIsNone(twin(**case))
                self.assertTrue(statements)
                self.assertEqual([sql for sql in statements if "document" in sql], [])
        self.assertEqual(twin()["events"], json.loads(json.dumps(session.to_dict()))["events"])
        self.assertIsNotNone(store.cached(session.key, str(compressed), [1000, 700] + inputs), "the parse moved to the compressed file")


class Imports(unittest.TestCase):
    def test_a_hook_does_not_import_the_package_scanner_or_an_http_stack(self):
        """#185"""
        code = ("import sys; before = set(sys.modules); import agent_session_sync.cli; "
                "print(sorted({'importlib.metadata'} & (set(sys.modules) - before)))")
        result = subprocess.run([sys.executable, "-c", code], cwd=str(Path(__file__).parents[1]), stdout=subprocess.PIPE,
                                universal_newlines=True, check=True)
        self.assertEqual(result.stdout.strip(), "[]")


class OpenDecodesOneConversation(CliWorkspace):
    """#186"""

    def opened(self, destination="claude"):
        decoded = []
        original = Session.from_dict.__func__

        def from_dict(cls, value):
            decoded.append(value.get("native_id") if isinstance(value, dict) else None)
            return original(cls, value)
        with mock.patch.object(Session, "from_dict", classmethod(from_dict)):
            status, output, errors = self.cli("open", destination, "--project", str(self.project), "--dry-run", "--json")
        self.assertEqual(status, 0, errors)
        return json.loads(output), decoded

    def test_open_picks_the_newest_conversation_and_decodes_only_that_one(self):
        self.cli("sync")
        listed = json.loads(self.cli("list", "--project", str(self.project), "--json")[1])
        newest = next(s for s in listed if s["harness"] != "claude")
        item, decoded = self.opened()
        self.assertTrue(item["source_key"].endswith(":" + newest["native_id"]))
        conversations = {IDS[name] for name in ("codex", "claude", "muse", "copilot")}  # agy's workspace is unknown here
        self.assertEqual(conversations & set(decoded), {newest["native_id"]})
        with contextlib.closing(sqlite3.connect(str(self.state / "sessions.sqlite3"))) as index:
            index.execute("DROP TRIGGER invalidate_sync_summary_on_update")
            index.execute("UPDATE sessions SET document='{}' WHERE key=?", (item["source_key"],))
            index.commit()
        self.assertEqual(self.opened()[0]["source_key"], item["source_key"], "a damaged cache falls back to the transcript")


class Logs(CliWorkspace):
    """#187"""

    def test_an_oversized_log_keeps_its_tail_in_place(self):
        self.state.mkdir()
        log, small = self.state / "sync.log", self.state / "memory-sync.log"
        lines = ["line {:07d}\n".format(n) for n in range(cli.LOG_CAP // 13 + 100)]
        log.write_text("".join(lines), encoding="utf-8")
        small.write_text("short\n", encoding="utf-8")
        with log.open("ab") as appending:  # as a running sync holds it
            inode = log.stat().st_ino
            cli.trim_logs(self.state)
            self.assertEqual(log.stat().st_ino, inode)
            self.assertLessEqual(log.stat().st_size, cli.LOG_TAIL)
            appending.write(b"appended\n")
        text = log.read_bytes().decode("utf-8").replace("\r\n", "\n")
        self.assertRegex(text, r"\Aline \d{7}\n")
        self.assertTrue(text.endswith(lines[-1].replace("\r\n", "\n") + "appended\n"))
        self.assertEqual(small.read_text(encoding="utf-8"), "short\n")

    def test_a_sync_trims_the_log_even_without_retention(self):
        self.write_config({"retention_days": 0})
        self.state.mkdir()
        (self.state / "sync.log").write_bytes(b"x\n" * cli.LOG_CAP)
        self.cli("sync", "--quiet")
        self.assertLessEqual((self.state / "sync.log").stat().st_size, cli.LOG_TAIL)

    def test_a_quiet_sync_reports_a_standing_error_once_a_day(self):
        path = self.paths["codex"]
        lines = path.read_text(encoding="utf-8").splitlines()
        path.write_text("\n".join([lines[0], "not a record"] + lines[1:]) + "\n", encoding="utf-8")
        status, _, errors = self.cli("sync", "--quiet")
        self.assertEqual(status, 1)
        self.assertIn(path.name, errors)
        status, _, errors = self.cli("sync", "--quiet")
        self.assertEqual((status, errors), (1, ""), "the exit status still tells")
        self.assertIn(path.name, self.cli("sync")[2], "a sync the user runs always reports it")
        self.paths["muse"].write_text("not a record\n{}\n", encoding="utf-8")
        errors = self.cli("sync", "--quiet")[2]
        self.assertIn(self.paths["muse"].name, errors, "a new error is reported at once")
        self.assertNotIn(path.name, errors)
        with mock.patch.object(cli.time, "time", return_value=time.time() + cli.REPORT_AGAIN_SECONDS + 1):
            self.assertIn(path.name, self.cli("sync", "--quiet", "--days", "100000")[2])

    def test_a_sync_without_a_stderr_leaves_the_error_to_one_that_has_the_log(self):
        """The Windows scheduled task runs under pythonw.exe, where sys.stderr is None."""
        path = self.paths["codex"]
        path.write_text(path.read_text(encoding="utf-8").replace("\n", "\nnot a record\n", 1), encoding="utf-8")
        self.write_config({"retention_days": 0})
        with mock.patch.object(cli, "discover", return_value=self.installations), mock.patch("sys.stdout", None), mock.patch("sys.stderr", None):
            self.assertEqual(cli.main(["--state-dir", str(self.state), "--config", str(self.config), "sync", "--quiet"]), 1)
        self.assertIn(path.name, self.cli("sync", "--quiet")[2])

    def test_a_sync_appends_to_its_log_after_a_trim_whatever_handle_it_inherited(self):
        """Append mode belongs to the process that opened the log on Windows, not to its child."""
        self.state.mkdir()
        log = self.state / "sync.log"
        log.write_bytes(b"old line\n" * (cli.LOG_CAP // 9 + 100))
        path = self.paths["codex"]
        path.write_text(path.read_text(encoding="utf-8").replace("\n", "\nnot a record\n", 1), encoding="utf-8")
        with log.open("r+b") as inherited:
            inherited.seek(0, os.SEEK_END)
            status = subprocess.run([sys.executable, str(Path(cli.__file__).resolve().parent.parent / "agent-session-sync.py"), "--state-dir", str(self.state),
                                     "--config", str(self.config), "sync", "--quiet"],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=inherited, timeout=120).returncode
        data = log.read_bytes()
        self.assertEqual(status, 1)
        self.assertNotIn(b"\0", data)
        self.assertLessEqual(len(data), cli.LOG_TAIL + 4096)
        self.assertTrue(data.startswith(b"old line\n"))
        self.assertIn(path.name.encode("ascii"), data[data.rindex(b"old line\n"):])


if __name__ == "__main__":
    unittest.main()
