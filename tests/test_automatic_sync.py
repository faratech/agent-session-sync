"""What automatic sync leaves out, and what it reads again."""
import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import contextlib
import json
import os
import shutil
import sqlite3
import time
import unittest
from pathlib import Path
from unittest import mock

from test_codex_rollouts import FORK, THREAD, CodexThreads, position
from test_live_findings import recent
from test_review_round import CliWorkspace
from test_review_round2 import compress
from test_sync import IDS, Workspace
from agent_session_sync import adapters as adapters_module, engine as engine_module
from agent_session_sync.adapters import INHERITED_UNAVAILABLE, get_adapters
from agent_session_sync.engine import Engine
from agent_session_sync.io import SyncError
from agent_session_sync.model import Session

RUN = "60000000-0000-7000-8000-000000000006"


class AutomaticWorkspace(CliWorkspace):
    def host_run(self, native_id=RUN, minutes=1, prompt=None):
        """A Claude transcript a host program started; with prompt, one its user then typed in."""
        path = self.adapters["claude"].home / "projects/project" / (native_id + ".jsonl")
        common = {"sessionId": native_id, "cwd": str(self.project), "timestamp": recent(minutes)}
        records = [dict(common, type="user", uuid="a", parentUuid=None, isMeta=True, origin={"kind": "unclassified"},
                        turnOrigin="host_synthetic", message={"role": "user", "content": "Summarize the build."}),
                   dict(common, type="assistant", uuid="b", parentUuid="a",
                        message={"role": "assistant", "content": [{"type": "text", "text": "The build is fine."}]})]
        if prompt:
            records.append(dict(common, type="user", uuid="c", parentUuid="b", message={"role": "user", "content": prompt}))
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        return path

    def only(self, *names):
        for name, path in self.paths.items():
            if name not in names:
                path.unlink()

    def transfers(self, engine, key):
        return [row[0] for row in engine.store.db.execute("SELECT destination FROM transfers WHERE source_key=?", (key,))]

    @contextlib.contextmanager
    def decoded(self):
        ids, original = [], Session.from_dict.__func__

        def from_dict(cls, value):
            ids.append(value.get("native_id"))
            return original(cls, value)
        with mock.patch.object(Session, "from_dict", classmethod(from_dict)):
            yield ids

    @contextlib.contextmanager
    def reads(self, *names):
        """The native ids whose transcripts are read."""
        ids = []
        with contextlib.ExitStack() as stack:
            for name in names or self.adapters:
                adapter = self.adapters[name]
                stack.enter_context(mock.patch.object(
                    adapter, "read", side_effect=lambda ref, read=adapter.read: ids.append(ref.native_id) or read(ref)))
            yield ids


class HostStartedRuns(AutomaticWorkspace):
    """#157: a run no user prompted is not handed off on its own."""

    def test_a_run_is_not_synced_and_takes_no_context_slot(self):
        self.only("codex")
        self.host_run()  # newer than the Codex conversation
        engine = self.engine()
        engine.sync(days=None)
        self.assertEqual(engine.errors, [])
        self.assertEqual(self.transfers(engine, "claude:default:" + RUN), [])
        self.assertEqual(set(self.transfers(engine, "codex:default:" + IDS["codex"])), {"claude", "muse", "agy", "copilot"})
        with self.decoded() as ids:
            engine.sync(days=None)
        self.assertNotIn(RUN, ids, "an unchanged run is not decoded again")

    def test_a_run_is_neither_injected_nor_in_the_way_of_an_injection(self):
        self.only("codex")
        self.host_run()
        engine = self.engine()
        for destination in ("muse", "claude"):  # for claude, its own newest session usually means: nothing to inject
            with self.subTest(destination=destination):
                self.assertEqual(engine.incoming(destination, str(self.project))["source_key"], "codex:default:" + IDS["codex"])

    def test_open_picks_the_newest_conversation_of_the_user(self):
        self.only("codex")
        self.host_run()
        os.utime(str(self.paths["codex"]))
        for cached in (False, True):
            with self.subTest(cached=cached):
                status, output, errors = self.cli("open", "muse", "--project", str(self.project), "--dry-run", "--json")
                self.assertEqual(status, 0, errors)
                self.assertEqual(json.loads(output)["source_key"], "codex:default:" + IDS["codex"])
                self.cli("sync")
        with mock.patch.object(engine_module.Engine, "load_sync_summary", side_effect=engine_module.SyncError("changed")):
            output = self.cli("open", "muse", "--project", str(self.project), "--dry-run", "--json")[1]
        self.assertEqual(json.loads(output)["source_key"], "codex:default:" + IDS["codex"])

    def test_it_is_listed_and_can_be_handed_off_by_name(self):
        self.host_run()
        self.assertIn(RUN, self.cli("list")[1])
        status, output, errors = self.cli("handoff", RUN, "--to", "codex", "--json")
        self.assertEqual(status, 0, errors)
        self.assertTrue(Path(json.loads(output)["target"]).is_file())

    def test_a_prompt_typed_into_it_makes_it_a_conversation(self):
        self.host_run()
        engine = self.engine()
        engine.sync(days=None)
        self.host_run(prompt="Now fix the warnings.")
        engine.sync(days=None)
        self.assertIn("codex", self.transfers(engine, "claude:default:" + RUN))

    def test_a_large_run_is_read_once_per_interval_and_holds_no_slot(self):
        self.only("codex")
        path = self.host_run()
        engine = self.engine()
        with mock.patch.object(engine_module, "HOT_BYTES", 1):
            engine.sync(source="claude", days=None)
            for pause in (0, engine_module.HOT_SECONDS + 5):
                self.append(path, {"type": "system", "sessionId": RUN, "uuid": "x%d" % pause, "parentUuid": "b"})
                os.utime(str(path), (time.time() - pause,) * 2)
                with self.reads("claude") as ids:
                    engine.sync(source="claude", days=None)
                self.assertEqual(ids, [])
        engine.sync(days=None)
        self.assertIn("muse", self.transfers(engine, "codex:default:" + IDS["codex"]))


class Skips(AutomaticWorkspace):
    """#180: sources with nothing to hand off are not decoded on every pass."""

    def setUp(self):
        super().setUp()
        self.live = self.engine()
        self.live.sync(source="muse", destination="codex", days=None)
        row = self.live.store.db.execute("SELECT document FROM transfers WHERE destination='codex'").fetchone()
        self.item = json.loads(row[0])
        self.empty = self.paths["codex"].with_name("rollout-2026-10-15T12-00-00-" + RUN + ".jsonl")
        self.empty.write_text(json.dumps({"timestamp": recent(5), "type": "session_meta", "payload": {"id": RUN, "cwd": str(self.project)}}) + "\n",
                              encoding="utf-8")
        self.live.sync(days=None)

    def second_pass(self):
        with self.decoded() as ids:
            self.live.sync(days=None)
        return {self.item["native_id"], RUN} & set(ids)

    def test_an_untouched_import_and_an_empty_rollout_are_skipped(self):
        self.assertEqual(self.second_pass(), set())
        self.assertEqual(self.live.errors, [])

    def test_a_continued_import_is_handed_off(self):
        self.second_pass()
        records = [{"timestamp": recent(1), "type": "response_item", "payload": {"type": "message", "role": role, "content": [
            {"type": kind, "text": text}]}} for role, kind, text in (("user", "input_text", "Go on."), ("assistant", "output_text", "Done."))]
        records.insert(1, {"timestamp": recent(1), "type": "event_msg", "payload": {"type": "user_message", "message": "Go on."}})
        for record in records:
            self.append(Path(self.item["target"]), record)
        self.live.sync(days=None)
        self.assertIn("claude", self.transfers(self.live, "codex:default:" + self.item["native_id"]))

    def test_what_a_skip_depends_on_ends_it(self):
        db = self.live.store.db
        rows = db.execute("SELECT count(*) FROM sync_skips").fetchone()[0]
        self.assertGreaterEqual(rows, 2)
        with mock.patch.object(engine_module, "LINEAGE_VERSION", engine_module.LINEAGE_VERSION + 1):
            self.assertEqual(self.second_pass(), {self.item["native_id"], RUN})
        self.second_pass()
        with self.subTest("a start hook bound a context to it"):
            db.execute("INSERT INTO metadata VALUES (?, ?)", ("binding:codex:" + RUN, self.item["id"]))
            db.commit()
            self.assertEqual(self.second_pass(), {RUN})
        with self.subTest("its index row changed"):
            db.execute("UPDATE sessions SET stat=stat WHERE key=?", ("codex:default:" + self.item["native_id"],))
            db.commit()
            self.assertIn(self.item["native_id"], self.second_pass())


class CacheKeys(AutomaticWorkspace):
    def adapters_with(self, options):
        adapters = get_adapters(self.installations, {"harnesses": options})
        self.adapters = adapters
        engine = Engine(adapters, self.state, False, {"auto_handoff_max_age_hours": None})
        self.addCleanup(engine.close)
        return engine

    def test_manual_and_automatic_runs_share_the_parse_cache(self):
        """#177: automation passes the homes and settings files; a typed command does not."""
        mapping = {"workspace_map": {IDS["agy"]: str(self.project)}}
        captured = {i.harness: {"home": i.home, "settings": str(self.base / (i.harness + ".json"))} for i in self.installations}
        captured["agy"].update(mapping)
        sessions = {s.key: s.revision for s in self.adapters_with(captured).scan(days=None)}
        self.assertEqual(len(sessions), len(IDS))
        engine = self.adapters_with({"agy": mapping})
        with self.reads() as ids:
            self.assertEqual({s.key: s.revision for s in engine.scan(days=None)}, sessions)
        self.assertEqual(ids, [])
        other = self.base / "other"
        other.mkdir()
        engine = self.adapters_with({"agy": {"workspace_map": {IDS["agy"]: str(other)}}})
        with self.reads("agy") as ids:
            engine.scan(days=None)
        self.assertEqual(ids, [IDS["agy"]], "workspace_map is what the parser reads")

    def test_a_new_antigravity_prompt_does_not_reread_the_other_conversations(self):
        """#165"""
        home = self.adapters["agy"].home
        shutil.copytree(str(home / "brain" / IDS["agy"]), str(home / "brain" / RUN))
        other = self.base / "other"
        other.mkdir()
        engine = self.adapters_with({})

        def prompt(native_id, workspace):
            with (home / "history.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"conversationId": native_id, "workspace": str(workspace), "display": "Hello."}) + "\n")
        prompt(IDS["agy"], self.project)
        prompt(RUN, self.project)
        self.assertEqual({s.workspace for s in engine.scan(harness="agy", days=None)}, {str(self.project)})
        prompt(IDS["agy"], self.project)
        with self.reads("agy") as ids:
            engine.scan(harness="agy", days=None)
        self.assertEqual(ids, [])
        (home / "cache").mkdir(exist_ok=True)
        (home / "cache/last_conversations.json").write_text(json.dumps({str(other): RUN}), encoding="utf-8")
        with self.reads("agy") as ids:
            sessions = {s.native_id: s.workspace for s in engine.scan(harness="agy", days=None)}
        self.assertEqual(ids, [RUN])
        self.assertEqual(sessions, {IDS["agy"]: str(self.project), RUN: str(other)})


class MissingAncestors(CodexThreads):
    def test_history_that_comes_back_is_picked_up_without_a_change_to_the_thread(self):
        """#152"""
        parent = self.rollout(THREAD, ("Build the parser.", "Built."), ("Drop it.", "Dropped."))
        self.rollout(FORK, ("Add tests.", "Added."), base=position(parent, "Drop it"), hour=12)
        away = self.base / "away.jsonl"
        parent.rename(away)
        engine = self.engine()
        key = "codex:default:" + FORK

        def synced():
            engine.sync(source="codex", destination="claude", days=None)
            self.assertEqual(engine.errors, [])
            item = engine.store.previous(key, "claude")
            return [e["text"] for e in json.loads(Path(item["archive"]).read_text(encoding="utf-8"))["events"]]
        for _ in range(2):
            self.assertEqual(synced(), ["Add tests.", "Added."])
            session = next(s for s in engine.scan(days=None) if s.key == key)
            self.assertIn(INHERITED_UNAVAILABLE, session.issues)
        with mock.patch.object(self.codex, "read", side_effect=AssertionError("read again")):
            synced()  # nothing changed, neither here nor where the history would be
        packed = compress(away)
        packed.rename(str(parent) + ".zst")
        with mock.patch.object(adapters_module, "zstd_available", return_value=False), \
                mock.patch.object(adapters_module, "read_zstd_head", side_effect=SyncError("no decoder")):
            self.assertEqual(synced(), ["Add tests.", "Added."])
            with mock.patch.object(self.codex, "read", side_effect=AssertionError("read again")):
                synced()
        self.assertEqual(synced(), ["Build the parser.", "Built.", "Add tests.", "Added."])  # a decoder was installed
        self.assertEqual(engine.store.missing_rollouts(), {})
        with mock.patch.object(self.codex, "read", side_effect=AssertionError("read again")):
            synced()  # complete now, so cached like any other


class OlderRelease(Workspace):
    def test_the_index_still_opens_and_writes_with_the_statements_of_2_2_3(self):
        engine = self.engine()
        engine.sync(days=None)
        engine.close()
        with contextlib.closing(sqlite3.connect(str(self.state / "sessions.sqlite3"))) as index:
            self.assertEqual(index.execute("PRAGMA user_version").fetchone()[0], 3)
            key = index.execute("SELECT key FROM sessions").fetchone()[0]
            for statement, count in (("INSERT OR REPLACE INTO sync_summaries VALUES ({})", 6), ("INSERT OR REPLACE INTO session_workspaces VALUES ({})", 4),
                                     ("INSERT OR REPLACE INTO revisions VALUES ({})", 3), ("INSERT OR REPLACE INTO transfers VALUES ({})", 4)):
                index.execute(statement.format(",".join("?" * count)), [key] + ["x"] * (count - 1))
            index.execute("INSERT OR REPLACE INTO sessions (key, source_path, stat, document, imported, lineage) VALUES (?, 'p', 's', '{}', 0, NULL)", (key,))
            index.execute("DELETE FROM sessions WHERE key=?", (key,))
            index.commit()


if __name__ == "__main__":
    unittest.main()
