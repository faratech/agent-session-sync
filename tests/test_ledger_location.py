import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import json
import os
import re
import unittest
from pathlib import Path
from unittest import mock

from test_prune import age, age_transfer
from test_review_round import CliWorkspace
from test_sync import IDS
from agent_session_sync import legacy
from agent_session_sync.adapters import SessionRef
from agent_session_sync.engine import Engine
from agent_session_sync.io import SyncError, read_records
from agent_session_sync.model import Event, Session
from agent_session_sync.prune import prune


class LedgerWorkspace(CliWorkspace):
    def grow(self, name="codex", text="A later turn."):
        self.append(self.paths[name], {"timestamp": "2026-10-15T12:00:00Z", "type": "response_item",
                                       "payload": {"type": "message", "role": "assistant",
                                                   "content": [{"type": "output_text", "text": text}]}})
        return self.read(name)

    def continue_import(self, item):
        """The user continues a Claude import."""
        target = Path(item["target"])
        records, _, _ = read_records(target)
        self.append(target, {"type": "user", "uuid": "continued", "parentUuid": records[-1]["uuid"],
                             "cwd": str(self.project), "timestamp": "2026-10-15T11:00:00Z",
                             "message": {"role": "user", "content": "Now add regression tests."}})
        return target

    def lineage_of(self, engine, item):
        return engine.lineage(self.adapters["claude"].read(SessionRef(item["native_id"], item["target"])))

    def reopened(self, engine, directory):
        engine.close()
        other = Engine(self.adapters, directory, False, {"auto_handoff_max_age_hours": None})
        self.addCleanup(other.close)
        return other

    def superseded_continuation(self, engine):
        """A continued import whose source was handed off again since, both past retention."""
        first = engine.handoff(self.read("codex"), "claude")
        target = self.continue_import(first)
        engine.scan(days=None, force=True)  # the index records the continued session
        second = engine.handoff(self.grow(), "claude")
        age_transfer(self.state, first, 30)
        age_transfer(self.state, second, 30)
        age([target], 30)
        return first


class MovedStateDirectory(LedgerWorkspace):
    """#178, #189: ledger paths are resolved in the state directory in use."""

    def move(self):
        moved = self.base / "moved state"
        self.state.rename(moved)
        return moved

    def test_a_moved_state_directory_keeps_lineage_handoffs_and_injection(self):
        engine = self.engine()
        engine.sync(days=None)
        first = next(json.loads(row[0]) for row in engine.store.db.execute(
            "SELECT document FROM transfers WHERE destination='claude' AND source_key LIKE 'codex:%'"))
        self.continue_import(first)
        full = len(self.read("codex").events) + 1
        self.assertEqual(len(self.lineage_of(engine, first).events), full)
        engine.sync(days=None)
        injected = engine.incoming("muse", str(self.project))
        before = engine.store.db.execute("SELECT count(*) FROM transfers").fetchone()[0]
        engine = self.reopened(engine, self._moved(engine))
        self.assertEqual(len(self.lineage_of(engine, first).events), full, "the parent archive is found")
        natives = {path: path.read_bytes() for path in self.base.glob("cl*/projects/*/*.jsonl")}
        engine.sync(days=None)  # renews the contexts and pointers a start hook uses
        self.assertEqual(engine.sync(days=None), [])
        self.assertEqual({path: path.read_bytes() for path in self.base.glob("cl*/projects/*/*.jsonl")}, natives)
        self.assertEqual(engine.errors, [])
        self.assertEqual(engine.store.db.execute("SELECT count(*) FROM transfers").fetchone()[0], before)
        again = engine.incoming("muse", str(self.project))
        self.assertEqual(again["id"], injected["id"])
        self.assertTrue(Path(again["context"]).is_file(), "a start hook can read the context it is given")
        named = re.search(r"(?m)^Full portable transcript: (.*)$", Path(again["context"]).read_text(encoding="utf-8")).group(1)
        self.assertTrue(Path(named).is_file(), "and the agent the archive it names")

    def test_a_start_hook_right_after_a_move_names_the_archive_where_it_is(self):
        engine = self.engine()
        engine.sync(days=None)
        given = engine.incoming("muse", str(self.project))
        noted = engine.handoff(self.read("codex"), "muse", note="Mind the tests.\nFull portable transcript: /quoted\nFull handoff note/details: /quoted")
        text = Path(given["context"]).read_text(encoding="utf-8")
        engine = self.reopened(engine, self._moved(engine))
        again = engine.incoming("muse", str(self.project))
        self.assertEqual(again["id"], given["id"])
        now = Path(again["context"]).read_text(encoding="utf-8")
        self.assertNotIn(str(self.state), now)
        self.assertIn("Full portable transcript: " + again["archive"], now)
        noted = engine.handoff(self.read("codex"), "muse", note=noted["note"])
        named = re.findall(r"(?m)^Full [a-z /]+: (.*)$", Path(noted["context"]).read_text(encoding="utf-8"))
        self.assertEqual(named, [noted["archive"], str(Path(noted["context"]).with_name("manifest.json")), "/quoted", "/quoted"])
        # A session that was given the text before the move is still recognized by it.
        session = Session("muse", "injected", str(self.project), [Event("c", "user", text), Event("p", "user", "Go on."), Event("a", "assistant", "Done.")],
                          provenance={"transfer_id": given["id"], "context": True})
        self.assertTrue(engine.lineage(session).parent)

    def test_repeating_an_open_after_a_move_keeps_the_lineage_of_the_first(self):
        engine = self.engine()
        first = engine.handoff(self.read("codex"), "muse", explicit=True)
        def launched():
            return Session("muse", "launched", str(self.project), [Event("l", "user", first["command"][-1]), Event("a", "assistant", "Continuing.")],
                           provenance={"transfer_id": first["id"], "context": True})
        parent = engine.lineage(launched()).parent
        self.assertTrue(parent)
        engine = self.reopened(engine, self._moved(engine))
        again = engine.handoff(self.read("codex"), "muse", explicit=True)
        self.assertEqual(again["id"], first["id"])
        self.assertNotEqual(again["command"], first["command"])
        self.assertEqual(engine.lineage(launched()).parent, parent)
        other = launched()
        other.events[0].text = other.events[0].text.replace(first["id"], "0" * 8 + first["id"][8:])
        self.assertFalse(engine.lineage(other).parent)

    def _moved(self, engine):
        engine.close()
        return self.move()

    def test_an_explicit_handoff_after_a_move_is_not_refused(self):
        engine = self.engine()
        for destination in ("claude", "muse"):
            engine.handoff(self.read("codex"), destination)
        engine = self.reopened(engine, self._moved(engine))
        for destination in ("claude", "muse"):
            with self.subTest(destination=destination):
                item = engine.handoff(self.read("codex"), destination)
                self.assertTrue(engine.complete(engine.store.transfer(item["id"])))
                if item.get("target"):
                    self.assertIsNone(self.lineage_of(engine, item), "still recognized as an untouched import")

    def test_prune_keeps_a_pinned_parent_after_a_move(self):
        engine = self.engine()
        first = self.superseded_continuation(engine)
        moved = self._moved(engine)
        engine = self.reopened(engine, moved)
        prune(engine.store, moved, 7)
        self.assertEqual(len(self.lineage_of(engine, first).events), len(self.read("codex").events))

    @unittest.skipIf(os.name == "nt", "symlinks need a privilege on Windows")
    def test_prune_keeps_a_pinned_parent_through_a_symlink(self):
        engine = self.engine()
        first = self.superseded_continuation(engine)
        alias = self.base / "alias"
        alias.symlink_to(self.state, target_is_directory=True)
        engine = self.reopened(engine, alias)
        prune(engine.store, alias, 7)
        self.assertTrue(Path(first["archive"]).is_file())
        self.assertEqual(len(self.lineage_of(engine, first).events), len(self.read("codex").events))


class LostLedger(LedgerWorkspace):
    """#190, #209: existing imports and their parents survive the loss of the ledger."""

    def lose(self, engine):
        engine.store.db.execute("DELETE FROM transfers")
        engine.store.db.commit()

    def test_imports_of_an_earlier_codex_version_are_adopted_not_refused(self):
        engine = self.engine()
        with mock.patch.object(legacy, "codex_cli_version", return_value="0.170.0"):
            item = engine.handoff(self.read("muse"), "codex")
        target = Path(item["target"])
        written = target.read_bytes()
        self.lose(engine)
        with mock.patch.object(legacy, "codex_cli_version", return_value="0.179.0"):
            for _ in range(2):
                engine.sync(source="muse", destination="codex", days=None)
                self.assertEqual(engine.errors, [])
        self.assertEqual(target.read_bytes(), written)
        row = engine.store.transfer(item["id"])
        self.assertEqual((row["state"], row["target_sha"]), ("complete", item["target_sha"]),
                         "its real digest is recorded, so prune can still tell it was never continued")

    def test_a_continued_import_is_adopted_without_a_digest_and_never_pruned(self):
        engine = self.engine()
        first = engine.handoff(self.read("codex"), "claude")
        target = self.continue_import(first)
        continued = target.read_bytes()
        self.lose(engine)
        engine.sync(source="codex", destination="claude", days=None)
        self.assertEqual(engine.errors, [])
        self.assertEqual(engine.store.transfer(first["id"])["target_sha"], "")
        second = engine.handoff(self.grow(), "claude")
        for item in (first, second):
            age_transfer(self.state, item, 30)
        age([target], 30)
        self.assertEqual(prune(engine.store, self.state, 7)["native_copies_removed"], 0)
        self.assertEqual(target.read_bytes(), continued)

    def imports(self):
        return sorted(p for pattern in ("claude/projects/*/*.jsonl", "codex/sessions/**/*.jsonl") for p in self.base.glob(pattern))

    def test_another_state_directory_adopts_the_imports_as_what_they_are(self):
        engine = self.engine()
        engine.sync(days=None)
        first = next(json.loads(row[0]) for row in engine.store.db.execute(
            "SELECT document FROM transfers WHERE destination='claude' AND source_key LIKE 'codex:%'"))
        self.continue_import(first)
        full = len(self.read("codex").events) + 1
        files, conversations = self.imports(), len(engine.scan(days=None))
        other = self.reopened(engine, self.base / "another state")
        other.sync(days=None)
        self.assertEqual(other.errors, [])
        self.assertEqual(len(other.scan(days=None)), conversations)
        self.assertEqual(len(self.lineage_of(other, first).events), full, "the continuation is merged with its parent")
        other.sync(days=None)
        self.assertEqual(other.sync(days=None), [])
        self.assertEqual(other.errors, [])
        written = [path for path in self.imports() if path not in files]
        # The continuation goes on twice: a pass without a ledger cannot tell where it came from.
        self.assertLessEqual(len(written), 2)

    def test_an_import_codex_archived_is_adopted_with_the_text_it_holds(self):
        engine = self.engine()
        item = engine.handoff(self.read("claude"), "codex")
        target = Path(item["target"])
        folder = self.base / "codex" / "archived_sessions"
        folder.mkdir()
        target.rename(folder / target.name)
        other = self.reopened(engine, self.base / "another state")
        again = other.handoff(self.read("claude"), "codex")
        self.assertEqual((again["id"], again["baseline_sha"]), (item["id"], item["baseline_sha"]))
        self.assertFalse(target.exists(), "it stays archived")

    def test_a_ledger_lost_with_the_state_directory_moved_is_rebuilt(self):
        for how in ("moved", "alias"):
            with self.subTest(how=how):
                if how == "alias" and os.name == "nt":
                    continue  # symlinks need a privilege on Windows
                self.doCleanups()
                self.setUp()
                engine = self.engine()
                engine.sync(days=None)
                engine.close()
                files = self.imports()
                (self.state / "sessions.sqlite3").unlink()
                directory = self.base / how
                if how == "moved":
                    self.state.rename(directory)
                else:
                    directory.symlink_to(self.state, target_is_directory=True)
                engine = self.reopened(engine, directory)
                engine.sync(days=None)
                self.assertEqual(engine.errors, [])
                self.assertEqual(engine.sync(days=None), [])
                self.assertEqual(self.imports(), files)

    def test_a_context_that_belongs_to_nobody_is_still_refused(self):
        engine = self.engine()
        item, files = engine.plan(self.read("codex"), "muse")
        Path(item["context"]).parent.mkdir(parents=True)
        Path(item["context"]).write_text("Notes of my own.\n", encoding="utf-8")
        with self.assertRaises(SyncError):
            engine.apply(item, files)

    def test_a_foreign_file_at_an_import_path_is_still_refused(self):
        engine = self.engine()
        for destination, content in (("claude", {"type": "user", "sessionId": "someone-else"}),
                                     ("codex", {"type": "session_meta", "payload": {"id": "someone-else"}})):
            with self.subTest(destination=destination):
                item, files = engine.plan(self.read("muse"), destination)
                target = Path(item["target"])
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(content) + "\n", encoding="utf-8")
                with self.assertRaises(SyncError):
                    engine.apply(item, files)

    def test_prune_keeps_the_parent_of_a_continuation_the_ledger_no_longer_knows(self):
        engine = self.engine()
        first = self.superseded_continuation(engine)
        full = len(self.lineage_of(engine, first).events)
        self.lose(engine)
        prune(engine.store, self.state, 7)
        self.assertEqual(len(self.lineage_of(engine, first).events), full)

    def test_prune_keeps_it_when_the_index_does_not_list_the_continuation_either(self):
        engine = self.engine()
        first = self.superseded_continuation(engine)
        os.utime(first["target"], None)  # touched after its manifest: continued
        self.lose(engine)
        engine.store.db.execute("DELETE FROM sessions")
        engine.store.db.commit()
        prune(engine.store, self.state, 7)
        self.assertTrue(Path(first["archive"]).is_file())

    def test_prune_finds_a_continuation_that_codex_compressed_or_archived(self):
        for place in ("compressed", "archived", "archived and compressed"):
            with self.subTest(place=place):
                self.doCleanups()
                self.setUp()
                engine = self.engine()
                first = engine.handoff(self.read("claude"), "codex")
                target = Path(first["target"])
                self.append(target, {"timestamp": "2026-10-15T11:00:00Z", "type": "event_msg", "payload": {"type": "user_message", "message": "Go on."}})
                self.append(self.paths["claude"], {"type": "user", "uuid": "later", "parentUuid": self.read("claude").events[-1].id,
                                                   "sessionId": IDS["claude"], "cwd": str(self.project), "timestamp": "2026-10-15T12:00:00Z",
                                                   "message": {"role": "user", "content": "A later turn."}})
                second = engine.handoff(self.read("claude"), "codex")
                self.assertNotEqual(second["id"], first["id"])
                age_transfer(self.state, first, 30)
                age_transfer(self.state, second, 30)
                age([target], 29)
                folder = target.parent if place == "compressed" else self.base / "codex" / "archived_sessions"
                folder.mkdir(exist_ok=True)
                target.rename(folder / (target.name + (".zst" if "compressed" in place else "")))
                self.lose(engine)
                prune(engine.store, self.state, 7)
                self.assertTrue(Path(first["archive"]).is_file())

    def test_prune_keeps_the_parent_of_a_continuation_adopted_long_after(self):
        engine = self.engine()
        first = engine.handoff(self.read("codex"), "claude")
        target = self.continue_import(first)
        self.lose(engine)
        again = engine.handoff(self.read("codex"), "claude", explicit=True)
        self.assertEqual((again["id"], again["target_sha"]), (first["id"], ""))
        second = engine.handoff(self.grow(), "claude")
        for item in (first, second):
            age_transfer(self.state, item, 30)
        age([target], 40)  # older than the manifest its adoption wrote
        prune(engine.store, self.state, 7)
        self.assertEqual(len(self.lineage_of(engine, first).events), len(self.read("codex").events))


class SelectionErrors(LedgerWorkspace):
    """#179: the reason a named transcript could not be read is reported."""

    def test_an_unreadable_transcript_gives_its_reason(self):
        path = self.paths["codex"]
        lines = path.read_text(encoding="utf-8").splitlines()
        path.write_text("\n".join([lines[0], "not a record"] + lines[1:]) + "\n", encoding="utf-8")
        native_id = IDS["codex"]
        engine = self.engine()
        with self.assertRaises(SyncError) as raised:
            engine.select(native_id)
        self.assertIn("cannot read session", str(raised.exception))
        self.assertIn(path.name, str(raised.exception))
        status, output, _ = self.cli("show", native_id, "--json")
        self.assertEqual(status, 1)
        self.assertIn("cannot read session", json.loads(output)["error"])

    def test_a_wrong_identifier_is_still_unknown(self):
        with self.assertRaises(SyncError) as raised:
            self.engine().select("no-such-session")
        self.assertIn("unknown session identifier", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
