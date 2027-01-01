"""Codex threads kept in several rollout files (forks and reverts)."""
import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import json
import os
import shutil
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from test_sync import IDS, Workspace
from test_review_round2 import compress
from agent_session_sync import adapters as adapters_module, engine as engine_module
from agent_session_sync.adapters import INHERITED_TOO_LARGE, INHERITED_UNAVAILABLE, SessionRef
from agent_session_sync.engine import file_sha
from agent_session_sync.io import find_program

THREAD, REVERTED, FORK, SECOND = ("20000000-0000-7000-8000-00000000000" + digit for digit in "1234")


def turn(prompt, reply, second=0):
    """One turn as Codex 0.179 records it in a paginated rollout."""
    stamp = "2026-10-15T11:%02d:%02dZ" % divmod(second, 60)
    return [{"timestamp": stamp, "type": "response_item", "payload": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": prompt}]}},
            {"timestamp": stamp, "type": "event_msg", "payload": {"type": "item_completed", "item": {
                "type": "UserMessage", "content": [{"type": "text", "text": prompt}]}}},
            {"timestamp": stamp, "type": "response_item", "payload": {
                "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": reply}]}}]


def position(path, before=None):
    """The history_base of a rollout continuing the one at path, up to the record holding `before`."""
    raw = Path(path).read_bytes()
    end = len(raw) if before is None else raw.rindex(b"\n", 0, raw.index(before.encode("utf-8"))) + 1
    return {"thread_id": Path(path).name[-42:-6], "end_ordinal_exclusive": raw[:end].count(b"\n"), "end_byte_offset": end}


class CodexThreads(Workspace):
    def setUp(self):
        super().setUp()
        self.codex = self.adapters["codex"]
        self.paths["codex"].unlink()  # only the threads each test writes

    def rollout(self, thread, *turns, rollout=None, base=None, hour=11, folder="sessions/2026/10/15", **meta):
        name = "rollout-2026-10-15T%02d-00-00-%s%s.jsonl" % (hour, thread, "_" + rollout if rollout else "")
        path = self.codex.home / folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = dict({"id": thread, "cwd": str(self.project), "history_mode": "paginated"}, **meta)
        if base:
            payload["history_base"] = base
        records = [{"timestamp": "2026-10-15T11:00:00Z", "type": "session_meta", "payload": payload}]
        for index, (prompt, reply) in enumerate(turns):
            records += turn(prompt, reply, hour * 60 + index)
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        return path

    def texts(self, path, thread=FORK):
        session = self.codex.read(SessionRef(thread, str(path)))
        return [e.text for e in session.events], session.issues


class InheritedHistory(CodexThreads):
    PARENT = (("Build the parser.", "Built."), ("Now drop the table.", "Dropped."))

    def test_a_fork_holds_the_history_before_it_and_not_the_turns_after_that(self):
        parent = self.rollout(THREAD, *self.PARENT)
        fork = self.rollout(FORK, ("Add tests.", "Added."), base=position(parent, "Now drop"), hour=12)
        texts, issues = self.texts(fork)
        self.assertEqual((texts, issues), (["Build the parser.", "Built.", "Add tests.", "Added."], []))
        session = self.codex.read(SessionRef(FORK, str(fork)))
        self.assertEqual((session.native_id, session.title, session.workspace), (FORK, "Build the parser.", str(self.project)))
        self.assertEqual(session.source_sha, adapters_module.digest(fork.read_bytes()))
        self.assertEqual(session.source_path, str(fork))

    def test_a_fork_of_a_fork_holds_the_whole_chain(self):
        parent = self.rollout(THREAD, *self.PARENT)
        fork = self.rollout(FORK, ("Add tests.", "Added."), ("Abandoned.", "Yes."), base=position(parent, "Now drop"), hour=12)
        second = self.rollout(SECOND, ("Write docs.", "Written."), base=position(fork, "Abandoned"), hour=13)
        self.assertEqual(self.texts(second, SECOND), (["Build the parser.", "Built.", "Add tests.", "Added.",
                                                       "Write docs.", "Written."], []))

    def test_archived_and_compressed_parents_are_read(self):
        for name, folder, packed in (("archived", "archived_sessions", False), ("compressed", "sessions/2026/10/14", True),
                                     ("both", "archived_sessions", True)):
            with self.subTest(name):
                parent = self.rollout(THREAD, *self.PARENT, folder=folder)
                fork = self.rollout(FORK, ("Add tests.", "Added."), base=position(parent, "Now drop"), hour=12)
                if packed:
                    parent = compress(parent)
                self.assertEqual(self.texts(fork), (["Build the parser.", "Built.", "Add tests.", "Added."], []))
                parent.unlink()

    def test_a_compressed_parent_is_read_with_only_the_zstd_command(self):
        if find_program("zstd") is None:
            self.skipTest("no zstd command")
        parent = self.rollout(THREAD, *self.PARENT)
        fork = self.rollout(FORK, ("Add tests.", "Added."), base=position(parent, "Now drop"), hour=12)
        compress(parent)
        with mock.patch.dict(sys.modules, {"compression": None, "compression.zstd": None, "zstandard": None}):
            self.assertEqual(self.texts(fork), (["Build the parser.", "Built.", "Add tests.", "Added."], []))

    def test_a_compressed_fork_is_read_with_its_history(self):
        parent = self.rollout(THREAD, *self.PARENT)
        fork = compress(self.rollout(FORK, ("Add tests.", "Added."), base=position(parent, "Now drop"), hour=12))
        self.assertEqual(self.texts(fork), (["Build the parser.", "Built.", "Add tests.", "Added."], []))

    def test_a_missing_parent_keeps_the_threads_own_turns_with_an_issue(self):
        parent = self.rollout(THREAD, *self.PARENT)
        fork = self.rollout(FORK, ("Add tests.", "Added."), ("More.", "Done."), base=position(parent, "Now drop"), hour=12)
        second = self.rollout(SECOND, ("Write docs.", "Written."), base=position(fork, "More"), hour=13)
        away = self.base / parent.name
        parent.rename(away)
        self.assertEqual(self.texts(fork), (["Add tests.", "Added.", "More.", "Done."], [INHERITED_UNAVAILABLE]))
        # The part of the chain that is still there directly precedes the thread's own turns.
        self.assertEqual(self.texts(second, SECOND), (["Add tests.", "Added.", "Write docs.", "Written."], [INHERITED_UNAVAILABLE]))
        away.rename(parent)
        self.assertEqual(self.texts(second, SECOND)[1], [])

    def test_a_position_that_does_not_fit_the_parent_is_not_used(self):
        parent = self.rollout(THREAD, *self.PARENT)
        end = position(parent, "Now drop")["end_byte_offset"]
        for bad in ({"end_byte_offset": end - 5}, {"end_byte_offset": parent.stat().st_size + 1}, {"end_byte_offset": 0},
                    {"end_byte_offset": str(end)}, {"thread_id": None}, {"thread_id": ["x"]}):
            with self.subTest(bad):
                fork = self.rollout(FORK, ("Add tests.", "Added."), base=dict(position(parent), **bad), hour=12)
                self.assertEqual(self.texts(fork), (["Add tests.", "Added."], [INHERITED_UNAVAILABLE]))
        fork = self.rollout(FORK, ("Add tests.", "Added."), base="elsewhere", hour=12)
        self.assertEqual(self.texts(fork), (["Add tests.", "Added."], [INHERITED_UNAVAILABLE]))

    def test_a_cycle_or_an_endless_chain_ends(self):
        first = self.rollout(THREAD, ("One.", "1."), base={"thread_id": FORK, "end_byte_offset": 9})
        fork = self.rollout(FORK, ("Two.", "2."), base=position(first), hour=12)
        self.assertEqual(self.texts(fork), (["One.", "1.", "Two.", "2."], [INHERITED_UNAVAILABLE]))
        parent = self.rollout(THREAD, *self.PARENT)
        fork = self.rollout(FORK, ("Two.", "2."), base=position(parent), hour=12)
        second = self.rollout(SECOND, ("Three.", "3."), base=position(fork), hour=13)
        with mock.patch.object(adapters_module, "MAX_ANCESTORS", 1):
            self.assertEqual(self.texts(second, SECOND), (["Two.", "2.", "Three.", "3."], [INHERITED_UNAVAILABLE]))

    def test_the_whole_chain_shares_one_read_limit(self):
        parent = self.rollout(THREAD, *self.PARENT)
        fork = self.rollout(FORK, ("Two.", "2."), base=position(parent), hour=12)
        second = self.rollout(SECOND, ("Three.", "3."), base=position(fork), hour=13)
        total = sum(path.stat().st_size for path in (parent, fork, second))
        with mock.patch.object(adapters_module, "MAX_TRANSCRIPT_BYTES", total):
            self.assertEqual(self.texts(second, SECOND)[1], [])
        with mock.patch.object(adapters_module, "MAX_TRANSCRIPT_BYTES", total - 1):
            self.assertEqual(self.texts(second, SECOND), (["Two.", "2.", "Three.", "3."], [INHERITED_TOO_LARGE]))

    def test_a_damaged_inherited_record_is_dropped_with_an_issue(self):
        parent = self.rollout(THREAD, *self.PARENT)
        parent.write_bytes(parent.read_bytes().replace(b"\n", b'\n\n{"torn\n', 1))
        fork = self.rollout(FORK, ("Add tests.", "Added."), base=position(parent, "Now drop"), hour=12)
        texts, issues = self.texts(fork)
        self.assertEqual(texts, ["Build the parser.", "Built.", "Add tests.", "Added."])
        self.assertEqual(issues, ["damaged record in inherited history dropped"])


class RevertedThreads(CodexThreads):
    def reverted(self):
        first = self.rollout(THREAD, ("Build the parser.", "Built."), ("Now drop the table.", "Dropped."))
        second = self.rollout(THREAD, ("Now keep the table.", "Kept."), rollout=REVERTED,
                              base=position(first, "Now drop"), hour=12)
        return first, second

    def test_a_reverted_thread_is_one_session_handed_off_once(self):
        _, second = self.reverted()
        self.assertEqual(list(self.codex.discover()), [SessionRef(THREAD, str(second))])
        engine = self.engine()
        with mock.patch.object(engine.store, "save_transfer", wraps=engine.store.save_transfer) as saved:
            self.assertEqual(len(engine.sync(source="codex", destination="claude", days=None)), 1)
            written = saved.call_count
            self.assertEqual(engine.sync(source="codex", destination="claude", days=None), [])
            self.assertEqual(saved.call_count, written)  # nothing for the ledger to change
        self.assertEqual(engine.errors, [])
        session, = engine.scan(harness="codex", days=None)
        self.assertEqual((session.native_id, session.issues), (THREAD, []))
        self.assertEqual([e.text for e in session.events], ["Build the parser.", "Built.", "Now keep the table.", "Kept."])

    def test_the_newest_rollout_wins_whichever_is_compressed(self):
        first, second = self.reverted()
        compressed = compress(second)
        self.assertEqual(list(self.codex.discover()), [SessionRef(THREAD, str(compressed))])
        compress(first)
        self.assertEqual(list(self.codex.discover()), [SessionRef(THREAD, str(compressed))])
        first, second = self.reverted()  # beside their compressed copies, as while Codex appends
        self.assertEqual(list(self.codex.discover()), [SessionRef(THREAD, str(second))])

    def test_an_abandoned_rollout_does_not_stand_in_for_an_unreadable_newer_one(self):
        first, second = self.reverted()
        compress(second)
        with mock.patch.object(adapters_module, "zstd_available", return_value=False):
            self.assertEqual(list(self.codex.discover()), [])

    def test_reverts_within_one_second_are_ordered_by_rollout_id(self):
        first, second = self.reverted()
        later = self.rollout(THREAD, ("Again.", "Yes."), rollout=SECOND, base=position(first, "Now drop"), hour=12)
        self.assertGreater(SECOND, REVERTED)
        self.assertEqual(list(self.codex.discover()), [SessionRef(THREAD, str(later))])

    def test_a_revert_named_with_an_earlier_local_time_is_the_newest(self):
        # Imports are named in UTC, Codex names a revert in local time.
        first = self.rollout(THREAD, ("Build the parser.", "Built."), ("Now drop the table.", "Dropped."))
        second = self.rollout(THREAD, ("Now keep the table.", "Kept."), rollout=REVERTED, base=position(first, "Now drop"), hour=6)
        self.assertEqual(list(self.codex.discover()), [SessionRef(THREAD, str(second))])

    def test_a_small_rollout_that_continues_a_large_one_is_not_snapshotted_on_every_sync(self):
        first = self.rollout(THREAD, ("Build the parser." + " Carefully." * 1000, "Built."), ("Now drop the table.", "Dropped."))
        second = self.rollout(THREAD, ("Now keep the table.", "Kept."), rollout=REVERTED, base=position(first, "Now drop"), hour=12)
        fork = self.rollout(FORK, ("Elsewhere.", "Yes."), base=position(second), hour=13)  # small, and so is its parent
        engine = self.engine()
        with mock.patch.object(engine_module, "HOT_BYTES", 10000):
            self.assertLess(fork.stat().st_size + second.stat().st_size, 5000)
            self.assertEqual({r["source_key"] for r in engine.sync(source="codex", days=None)}, {"codex:default:" + t for t in (THREAD, FORK)})
            for path in (second, fork):
                with path.open("a", encoding="utf-8") as stream:
                    stream.writelines(json.dumps(r) + "\n" for r in turn("Go on.", "Gone.", 900))
            self.assertEqual(engine.sync(source="codex", days=None), [])
            self.assertEqual(len(engine.deferred_sources), 2)
            self.assertTrue(engine.sync(source="codex", days=None, fresh={"codex:default:" + FORK}))  # its own hook asked
            quiet = time.time() - engine_module.QUIET_SECONDS
            os.utime(str(second), (quiet, quiet))
            self.assertTrue(engine.sync(source="codex", days=None))
        self.assertEqual(engine.errors, [])

    def test_the_size_of_a_chain_counts_what_can_be_read(self):
        first = self.rollout(THREAD, ("Build the parser.", "Built."), ("Now drop the table.", "Dropped."))
        second = self.rollout(THREAD, ("Now keep the table.", "Kept."), rollout=REVERTED, base=position(first, "Now drop"), hour=12)
        fork = self.rollout(FORK, ("Elsewhere.", "Yes."), base=position(second), hour=13)
        size = second.stat().st_size
        whole = size + position(first, "Now drop")["end_byte_offset"]
        self.assertEqual(self.codex.inherited_size(str(fork)), whole)
        if find_program("zstd"):
            compress(second)
            with mock.patch.dict(sys.modules, {"compression": None, "compression.zstd": None, "zstandard": None}):
                self.assertEqual(self.codex.inherited_size(str(fork)), whole)
        first.unlink()  # its turns are not in the handoff either
        self.assertEqual(self.codex.inherited_size(str(fork)), size)

    def test_the_folders_are_walked_once_for_all_rollouts_being_written(self):
        first = self.rollout(THREAD, ("Build the parser.", "Built."))
        for number, thread in enumerate((FORK, SECOND)):
            self.rollout(thread, ("Go on.", "Gone."), base=position(first), hour=12 + number)
        self.rollout("20000000-0000-7000-8000-000000000009", base=position(first), hour=15, source={"subagent": {}})
        engine = self.engine()
        engine.scan(harness="codex", days=None)
        with mock.patch.object(self.codex, "copies", wraps=self.codex.copies) as copies:
            engine.scan(harness="codex", days=None)
        self.assertEqual(copies.call_count, 1)

    def test_copies_of_one_rollout_are_still_reported(self):
        _, second = self.reverted()
        copy = second.with_name("rollout-copy-" + second.name[-79:])  # <thread>_<rollout>.jsonl, no time
        copy.write_bytes(second.read_bytes())
        self.assertEqual({ref.path for ref in self.codex.discover()}, {str(second), str(copy)})
        session, = self.engine().scan(harness="codex", days=None)
        self.assertIn("also stored at", session.issues[0])


class MissingHistory(CodexThreads):
    """What a sync keeps of a thread while the rollouts it continues cannot be read."""

    def setUp(self):
        super().setUp()
        self.first = self.rollout(THREAD, ("One.", "1."), ("Cut.", "c"))
        self.second = self.rollout(SECOND, ("Two.", "2."), ("Cut.", "c"), base=position(self.first, "Cut."), hour=12)
        self.fork = self.rollout(FORK, ("Three.", "3."), base=position(self.second, "Cut."), hour=13)
        self.live = self.engine()

    def prompts(self):
        """The fork's prompts as a sync sees them."""
        session = next(s for s in self.live.scan(harness="codex", days=None) if s.native_id == FORK)
        return "".join(e.text for e in session.events if e.kind == "user")

    def test_an_older_gap_does_not_bring_back_the_parse_before_a_nearer_one_was_closed(self):
        self.first.unlink()
        away = self.base / "away"
        self.second.rename(away)
        self.assertEqual([self.prompts() for _ in range(3)], ["Three."] * 3)
        away.rename(self.second)
        self.assertEqual([self.prompts() for _ in range(4)], ["Two.Three."] * 4)

    def test_choosing_a_thread_by_id_does_not_replace_its_complete_parse(self):
        self.assertEqual(self.prompts(), "One.Two.Three.")
        self.first.unlink()
        self.assertEqual(len(self.live.select(FORK).events), 4)
        self.assertEqual([self.prompts() for _ in range(3)], ["One.Two.Three."] * 3)

    def test_history_that_becomes_readable_is_noticed(self):
        allowed, access, opened = [False], os.access, open
        def reading(path, *args, **kwargs):
            if str(path) == str(self.second) and not allowed[0]:
                raise PermissionError(13, "Permission denied")
            return opened(path, *args, **kwargs)
        with mock.patch.object(adapters_module, "open", reading, create=True), \
             mock.patch.object(adapters_module.os, "access", lambda path, mode: allowed[0] if str(path) == str(self.second) else access(path, mode)):
            self.assertEqual([self.prompts() for _ in range(3)], ["Three."] * 3)
            allowed[0] = True
            self.assertEqual([self.prompts() for _ in range(3)], ["One.Two.Three."] * 3)

    def test_a_decoder_that_failed_is_tried_again_the_next_day(self):
        with mock.patch.object(self.codex, "read_prefix", side_effect=OSError("no memory")):
            self.assertEqual([self.prompts() for _ in range(3)], ["Three."] * 3)
        self.assertEqual(self.prompts(), "Three.")
        now = time.time()
        with mock.patch.object(adapters_module.time, "time", lambda: now + 86400):
            self.assertEqual(self.prompts(), "One.Two.Three.")
        self.assertEqual(self.prompts(), "One.Two.Three.")

    def test_a_thread_that_is_gone_is_forgotten(self):
        self.first.unlink()
        self.prompts()
        self.assertEqual(set(self.live.store.missing_rollouts()), {"codex:default:" + t for t in (SECOND, FORK)})
        self.fork.unlink()
        self.live.scan(harness="codex", days=None)
        self.assertEqual(set(self.live.store.missing_rollouts()), {"codex:default:" + SECOND})

    @unittest.skipUnless(find_program("zstd"), "needs a zstd encoder")
    def test_a_thread_compressed_while_it_is_scanned_is_still_read(self):
        self.first.unlink()
        self.prompts()
        found = list(self.codex.discover())
        compress(self.fork)
        with mock.patch.object(self.codex, "discover", lambda: found):
            self.assertEqual(self.prompts(), "Two.Three.")
        self.assertEqual(self.live.errors, [])


class ForkedImports(CodexThreads):
    """An import continued in a fork, or after a revert, is still linked to its source conversation."""

    def setUp(self):
        super().setUp()
        self.item = self.engine().handoff(self.read("muse"), "codex")
        self.target = Path(self.item["target"])

    def continued(self, thread, **kwargs):
        with self.target.open("a", encoding="utf-8") as stream:
            stream.writelines(json.dumps(r) + "\n" for r in turn("Abandoned.", "Yes.", 700))
        return self.rollout(thread, ("Ship it.", "Shipped."), base=position(self.target, "Abandoned"), hour=12, **kwargs)

    def lineage(self, path, thread):
        engine = self.engine()
        return engine.lineage(self.codex.read(SessionRef(thread, str(path))))

    def test_a_fork_or_a_revert_links_to_the_source(self):
        source = self.read("muse")
        for thread, kwargs in ((FORK, {}), (self.item["native_id"], {"rollout": REVERTED})):
            with self.subTest(thread):
                path = self.continued(thread, **kwargs)
                session = self.lineage(path, thread)
                self.assertEqual(session.parent, "{}@{}".format(source.key, self.item["source_revision"]))
                self.assertEqual([e.text for e in session.events], [e.text for e in source.events] + ["Ship it.", "Shipped."])
                self.assertEqual((session.title, session.issues), (source.title, []))
                path.unlink()

    def test_a_fork_keeps_the_provenance_written_in_the_import(self):
        written = json.loads(self.target.read_text(encoding="utf-8").splitlines()[0])["agent_session_sync"]
        path = self.continued(FORK)
        self.assertEqual(self.codex.read(SessionRef(FORK, str(path))).provenance, written)
        # So it is recognized without the prepared context, which prune removes.
        shutil.rmtree(str(Path(self.item["context"]).parent))
        self.assertTrue(self.lineage(path, FORK).parent.startswith(self.item["source_key"] + "@"))

    def test_the_inherited_import_is_checked_against_what_was_written(self):
        raw = self.target.read_bytes()
        self.target.write_bytes(raw.replace(b"Ready to continue", b"Ready to proceed!"))
        session = self.lineage(self.continued(FORK), FORK)
        self.assertEqual(session.issues, ["imported prefix changed; preserving complete branch snapshot"])
        self.assertEqual(session.parent, self.item["source_key"])

    def test_a_fork_without_turns_of_its_own_is_only_the_import(self):
        fork = self.rollout(FORK, base=position(self.target), hour=12)
        self.assertEqual(len(self.codex.read(SessionRef(FORK, str(fork))).events), 2)
        self.assertIsNone(self.lineage(fork, FORK))

    def test_a_scan_lists_the_continued_import_once(self):
        path = self.continued(self.item["native_id"], rollout=REVERTED)
        session, = self.engine().scan(harness="codex", days=None)
        self.assertEqual((session.source_path, session.native_id), (str(path), self.item["native_id"]))
        self.assertTrue(session.parent.startswith(self.item["source_key"] + "@"))


class ForkedV1Imports(CodexThreads):
    def test_a_fork_or_a_revert_of_a_v1_import_is_handed_off(self):
        v1 = {"base_instructions": {"text": "External import of Claude Code session " + IDS["claude"]}}
        written = self.rollout(THREAD, ("Build the parser.", "Built."), **v1)
        engine = self.engine()
        engine.store.db.execute("INSERT INTO legacy_targets VALUES (?, ?, ?, ?)",
                                (str(self.paths["claude"]), "codex", str(written), file_sha(written)))
        engine.store.db.commit()
        with written.open("a", encoding="utf-8") as stream:
            stream.writelines(json.dumps(r) + "\n" for r in turn("Kept.", "Yes.", 700) + turn("Withdrawn.", "No.", 720))
        base = position(written, "Withdrawn.")
        for thread, kwargs in ((FORK, {}), (THREAD, {"rollout": REVERTED})):
            with self.subTest(thread):
                path = self.rollout(thread, ("Edited.", "Done."), base=base, hour=12, **dict(v1, **kwargs))
                session = next(s for s in engine.scan(harness="codex", days=None) if s.source_path == str(path))
                self.assertEqual([e.text for e in session.events if e.kind == "user"], ["Build the parser.", "Kept.", "Edited."])
                self.assertEqual(session.parent, "legacy:" + str(self.paths["claude"]))
        # Archived or deleted, the import no longer has its registered path. The fork's own turns stay.
        fork = next((self.codex.home / "sessions").rglob("*{}.jsonl".format(FORK)))
        archived = self.codex.home / "archived_sessions" / written.name
        archived.parent.mkdir()
        original = written.read_bytes()
        written.rename(archived)
        def forked():
            session = next(s for s in engine.scan(harness="codex", days=None) if s.source_path == str(fork))
            return [e.text for e in session.events if e.kind == "user"], session.parent
        self.assertEqual(forked(), (["Build the parser.", "Kept.", "Edited."], "legacy:" + str(self.paths["claude"])))
        archived.unlink()
        with fork.open("a", encoding="utf-8") as stream:
            stream.writelines(json.dumps(r) + "\n" for r in turn("Again.", "Done.", 900))
        self.assertEqual(forked()[0], ["Edited.", "Again."])
        written.write_bytes(original)
        idle = self.rollout(SECOND, base=base, hour=13, **v1)  # no turn of its own: the thread it was forked from has it all
        self.assertNotIn(str(idle), [s.source_path for s in engine.scan(harness="codex", days=None)])
        with idle.open("a", encoding="utf-8") as stream:  # nor is context Codex adds a turn of its own
            stream.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "<environment_context>\n</environment_context>"}]}}) + "\n")
        self.assertNotIn(str(idle), [s.source_path for s in engine.scan(harness="codex", days=None)])


def image(number, path="/tmp/shot.png"):
    """The three content blocks Codex writes for a local image."""
    return [{"type": "input_text", "text": '<image name=[Image #{}] path="{}">'.format(number, path)},
            {"type": "input_image", "image_url": "data:image/png;base64,AAA{}".format(number), "detail": "high"},
            {"type": "input_text", "text": "</image>"}]


AUDIO = [{"type": "input_text", "text": '<audio name=[Audio #1] path="/tmp/note.wav">'},
         {"type": "input_audio", "audio_url": "data:audio/wav;base64,AAAA"}, {"type": "input_text", "text": "</audio>"}]


class AttachedMedia(CodexThreads):
    """Codex wraps attached media in text blocks that are not part of the prompt."""

    def events(self, content, item, older=None):
        records = [{"type": "session_meta", "payload": {"id": THREAD, "cwd": str(self.project)}},
                   {"type": "response_item", "payload": {"type": "message", "role": "user", "content": content}},
                   {"type": "event_msg", "payload": older or {"type": "item_completed", "item": {"type": "UserMessage", "content": item}}},
                   {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                                         "content": [{"type": "output_text", "text": "A login form."}]}}]
        session = self.codex.parse(records, SessionRef(THREAD, "rollout.jsonl"))
        self.assertEqual(session.events.pop().text, "A login form.")
        return [(e.kind, e.data["reference"] if e.kind == "attachment" else e.text) for e in session.events]

    def test_a_prompt_with_local_media_is_kept_without_the_labels(self):
        said, local = {"type": "text", "text": "What is this?"}, {"type": "local_image", "path": "/tmp/shot.png"}
        typed = [{"type": "input_text", "text": "What is this?"}]
        first, second = ("attachment", "data:image/png;base64,AAA1"), ("attachment", "data:image/png;base64,AAA2")
        prompt = ("user", "What is this?")
        for name, content, item, expected in (
                ("one image", image(1) + typed, [local, said], [prompt, first]),
                ("two images", image(1) + image(2) + typed, [local, local, said], [prompt, first, second]),
                ("text first", typed + image(1), [said, local], [prompt, first]),
                ("image only", image(1), [local], [first]),
                ("plain label", [{"type": "input_text", "text": "<image>"}, image(1)[1], {"type": "input_text", "text": "</image>"}] + typed,
                 [{"type": "image", "image_url": "data:image/png;base64,AAA1"}, said], [prompt, first]),
                ("audio", AUDIO + typed, [{"type": "local_audio", "path": "/tmp/note.wav"}, said], [prompt, ("attachment", "")])):
            with self.subTest(name):
                self.assertEqual(self.events(content, item), expected)
        older = {"type": "user_message", "message": "What is this?", "images": [], "local_images": ["/tmp/shot.png"]}
        self.assertEqual(self.events(image(1) + typed, None, older), [prompt, first])

    def test_a_prompt_of_several_texts_is_kept(self):
        first, second = {"type": "input_text", "text": "What is this?"}, {"type": "input_text", "text": "And why?"}
        older = {"type": "user_message", "message": "What is this?And why?", "images": [], "local_images": ["/tmp/shot.png"]}
        expected = [("user", "What is this?\nAnd why?"), ("attachment", "data:image/png;base64,AAA1")]
        self.assertEqual(self.events([first] + image(1) + [second], None, older), expected)
        self.assertEqual(self.events([first, second], None, dict(older, local_images=[])), expected[:1])
        omitted = {"type": "input_text", "text": "image content omitted because it could not be processed"}
        self.assertEqual(self.events([first, omitted, second], None, older), [("user", "What is this?And why?")])
        self.assertEqual(self.events([first, {"type": "input_text", "text": None}, second], None, older), expected[:1])

    def test_label_text_the_user_typed_is_kept(self):
        for value in ("</image>", "<image>", "<image name=x>", "Close it with\n</image>"):
            with self.subTest(value):
                self.assertEqual(self.events([{"type": "input_text", "text": value}], [{"type": "text", "text": value}]), [("user", value)])
        # Next to an image of its own, but not a label of that image.
        content = [{"type": "input_text", "text": "</audio>"}] + image(1)[1:2] + [{"type": "input_text", "text": "<image>"}]
        item = [{"type": "text", "text": "</audio>"}, {"type": "image", "image_url": "x"}, {"type": "text", "text": "<image>"}]
        self.assertEqual(self.events(content, item)[0], ("user", "</audio>\n<image>"))

    def test_a_prompt_whose_image_could_not_be_attached_is_kept(self):
        note = {"type": "input_text", "text": "Image located at `/tmp/shot.png` is invalid: unknown format"}
        typed, said = {"type": "input_text", "text": "What is this?"}, {"type": "text", "text": "What is this?"}
        local = {"type": "local_image", "path": "/tmp/shot.png"}
        older = {"type": "user_message", "message": "What is this?", "local_images": ["/tmp/shot.png"]}
        self.assertEqual(self.events([note, typed], [local, said]), [("user", "What is this?")])
        self.assertEqual(self.events([typed, note], [said, local]), [("user", "What is this?")])
        self.assertEqual(self.events([note, typed], None, older), [("user", "What is this?")])
        # The same for an image pasted into a client, and for one between two texts.
        omitted = {"type": "input_text", "text": "image content omitted because it could not be processed"}
        pasted = {"type": "image", "image_url": "data:image/svg+xml;base64,AAAA"}
        self.assertEqual(self.events([omitted, typed], [pasted, said]), [("user", "What is this?")])
        older = {"type": "user_message", "message": "What is this?", "images": [pasted["image_url"]]}
        self.assertEqual(self.events([omitted, typed], None, older), [("user", "What is this?")])
        label, end = image(1)[0], image(1)[2]
        self.assertEqual(self.events([typed, label, omitted, end, {"type": "input_text", "text": "And why?"}],
                                     [said, local, {"type": "text", "text": "And why?"}]), [("user", "What is this?\nAnd why?")])
        self.assertEqual(self.events([typed, omitted], [{"type": "text", "text": "What is this?\nAnd why?"}, local]), [])
        # Without an attachment, text around the prompt means another message (injected instructions).
        self.assertEqual(self.events([note, typed], [said]), [])


class RolledBackTurns(CodexThreads):
    """Older Codex releases undo turns with a thread_rolled_back record instead of a new rollout."""

    @staticmethod
    def rolled_back(count):
        return {"type": "event_msg", "payload": {"type": "thread_rolled_back", "num_turns": count}}

    def events(self, *records):
        head = {"type": "session_meta", "payload": {"id": THREAD, "cwd": str(self.project)}}
        return [e.text for e in self.codex.parse([head, *records], SessionRef(THREAD, "rollout.jsonl")).events]

    def test_undone_turns_are_dropped(self):
        one, two, three = turn("One.", "1."), turn("Two.", "2."), turn("Three.", "3.")
        first, second, third = ["One.", "1."], ["Two.", "2."], ["Three.", "3."]
        for records, expected in (
                (one + two + [self.rolled_back(1)], first),
                (one + two + three + [self.rolled_back(2)], first),
                (one + two + [self.rolled_back(1)] + three, first + third),
                (one + two + three + [self.rolled_back(1), self.rolled_back(1)], first),
                (one + two + [self.rolled_back(9)] + three, third),
                ([self.rolled_back(1)] + one, first),
                (one + two + [self.rolled_back(0)], first + second),
                (one + two + [self.rolled_back(None)], first + second)):
            with self.subTest(expected=expected, records=len(records)):
                self.assertEqual(self.events(*records), expected)

    def test_a_prompt_that_is_only_an_image_counts_as_a_turn(self):
        shown = turn("", "A login form.")
        shown[0]["payload"]["content"] = image(1)
        shown[1]["payload"]["item"]["content"] = [{"type": "local_image", "path": "/tmp/shot.png"}]
        self.assertEqual(self.events(*turn("One.", "1."), *shown, self.rolled_back(1)), ["One.", "1."])

    def test_an_import_whose_only_continuation_was_undone_is_not_exported(self):
        engine = self.engine()
        item = engine.handoff(self.read("muse"), "codex")
        with open(item["target"], "a", encoding="utf-8") as stream:
            stream.writelines(json.dumps(r) + "\n" for r in turn("Ship it.", "Shipped.") + [self.rolled_back(1)])
        self.assertIsNone(engine.lineage(self.codex.read(SessionRef(item["native_id"], item["target"]))))


if __name__ == "__main__":
    unittest.main()
