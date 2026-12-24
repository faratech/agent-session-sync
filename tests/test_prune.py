import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import contextlib
import io
import itertools
import os
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from test_sync import Workspace
from agent_session_sync import cli
from agent_session_sync.adapters import SessionRef
from agent_session_sync.io import TEMPORARY_PREFIX, read_records
from agent_session_sync import engine as engine_module
from agent_session_sync.prune import (DEFAULT_RETENTION_DAYS, PRUNE_INTERVAL_SECONDS, SETTLE_SECONDS,
                                       THIN_BUCKET_SECONDS, delete_codex_copies, due, mark_pruned, prune, retention_from)
from agent_session_sync.store import single_flight

DAY = 86400


def age(paths, days):
    stamp = time.time() - days * DAY
    for path in paths:
        path = Path(path)
        if path.exists():
            os.utime(path, (stamp, stamp))


# Transfers aged one after another get strictly increasing times. A coarse clock (Windows before
# Python 3.13) can return the same time twice, and prune breaks a tie between two snapshots by name.
_order = itertools.count()


def age_transfer(state, item, days):
    stamp_transfer(item, time.time() - days * DAY + next(_order) * 0.01)


def stamp_transfer(item, stamp):
    folder = Path(item["context"]).parent
    archive = Path(item["archive"])
    targets = [item["target"]] if item.get("target") else []
    for path in [p for p in folder.rglob("*")] + [folder, archive, archive.with_suffix(".md")] + targets:
        if Path(path).exists():
            os.utime(path, (stamp, stamp))


class PruneTests(Workspace):
    def grow(self, name, text):
        self.append(self.paths[name], {"timestamp": "2026-10-15T12:00:00Z", "type": "response_item",
                                       "payload": {"type": "message", "role": "assistant",
                                                   "content": [{"type": "output_text", "text": text}]}})
        return self.read(name)

    def two_revisions(self, engine):
        first = engine.handoff(self.read("codex"), "claude")
        second = engine.handoff(self.grow("codex", "A later turn."), "claude")
        self.assertNotEqual(first["source_revision"], second["source_revision"])
        return first, second

    def test_superseded_snapshot_and_handoff_are_removed_after_retention(self):
        engine = self.engine()
        first, second = self.two_revisions(engine)
        engine.sync(destination="claude")   # every other route exists before the prune
        everything = list(engine.store.db.execute("SELECT document FROM transfers"))
        for (document,) in everything:
            age_transfer(self.state, __import__("json").loads(document), 30)
        latest = [r[0] for r in engine.store.db.execute(
            "SELECT id FROM transfers WHERE rowid IN (SELECT MAX(rowid) FROM transfers GROUP BY source_key, destination)")]
        self.assertGreater(len(latest), 1, "several routes, so most latest transfers are not the inbox pointer")
        report = prune(engine.store, self.state, 7)
        for transfer_id in latest:
            self.assertTrue(engine.complete(engine.store.transfer(transfer_id)), "every route's newest transfer stays complete")
        self.assertFalse(Path(first["context"]).parent.exists())
        self.assertFalse(Path(first["archive"]).exists())
        self.assertFalse(Path(first["archive"]).with_suffix(".md").exists())
        self.assertTrue(Path(second["archive"]).is_file())
        self.assertTrue(engine.complete(engine.store.transfer(second["id"])), "the newest transfer per route stays complete")
        self.assertEqual((report["handoffs_removed"], report["archives_removed"]), (1, 1))
        self.assertGreater(report["bytes_freed"], 0)
        files = {str(p): p.read_bytes() for p in self.state.rglob("*") if p.is_file() and p.suffix != ".sqlite3"}
        self.assertEqual(engine.sync(destination="claude"), [], "nothing is re-rendered after a prune")
        self.assertEqual({str(p): p.read_bytes() for p in self.state.rglob("*") if p.is_file() and p.suffix != ".sqlite3"}, files)

    def test_nothing_inside_the_retention_window_is_removed(self):
        engine = self.engine()
        first, _ = self.two_revisions(engine)
        report = prune(engine.store, self.state, 7)
        self.assertEqual((report["handoffs_removed"], report["archives_removed"]), (0, 0))
        self.assertTrue(Path(first["archive"]).is_file())

    def test_a_continued_import_keeps_its_parent_archive(self):
        engine = self.engine()
        first, second = self.two_revisions(engine)
        target = Path(first["target"])
        records, _, _ = read_records(target)
        self.append(target, {"type": "user", "uuid": "continued", "parentUuid": records[-1]["uuid"],
                             "cwd": str(self.project), "timestamp": "2026-10-15T11:00:00Z",
                             "message": {"role": "user", "content": "Now add regression tests."}})
        age_transfer(self.state, first, 30)
        age_transfer(self.state, second, 30)
        os.utime(target, None)   # continued just now, after its manifest was written
        prune(engine.store, self.state, 7)
        self.assertTrue(Path(first["archive"]).is_file(), "the continuation's parent archive is pinned")
        continued = engine.lineage(self.adapters["claude"].read(SessionRef(first["native_id"], str(target))))
        self.assertEqual(len(continued.events), len(self.read("codex").events), "the lineage still rebuilds the full parent")

    def test_a_continuation_recorded_in_the_ledger_is_kept_after_its_file_ages(self):
        engine = self.engine()
        first, second = self.two_revisions(engine)
        target = Path(first["target"])
        records, _, _ = read_records(target)
        self.append(target, {"type": "user", "uuid": "continued", "parentUuid": records[-1]["uuid"],
                             "cwd": str(self.project), "timestamp": "2026-10-15T11:00:00Z",
                             "message": {"role": "user", "content": "Now add regression tests."}})
        engine.scan(days=None, force=True)   # the ledger records the continued session
        age_transfer(self.state, first, 30)
        age_transfer(self.state, second, 30)
        age([target], 30)
        prune(engine.store, self.state, 7)
        self.assertTrue(Path(first["archive"]).is_file())

    def test_the_newest_snapshot_of_a_conversation_is_never_removed(self):
        engine = self.engine()
        folder = self.state / "archives" / "orphaned"
        folder.mkdir(parents=True)
        older, newer = folder / ("a" * 64 + ".json"), folder / ("b" * 64 + ".json")
        for path in (older, newer, older.with_suffix(".md"), newer.with_suffix(".md")):
            path.write_text("{}", encoding="utf-8")
        age([older, older.with_suffix(".md")], 40)
        age([newer, newer.with_suffix(".md")], 30)
        prune(engine.store, self.state, 7)
        self.assertFalse(older.exists())
        self.assertTrue(newer.is_file() and newer.with_suffix(".md").is_file())

    def test_snapshots_aged_at_one_clock_reading_keep_the_newest_transfer(self):
        engine = self.engine()
        items = self.revisions(engine, 4)
        frozen = time.time()
        with mock.patch.object(time, "time", return_value=frozen):
            for item in items:
                age_transfer(self.state, item, 30)
        stamps = [Path(item["archive"]).stat().st_mtime for item in items]
        self.assertEqual(sorted(set(stamps)), stamps, "each later transfer is strictly newer")
        prune(engine.store, self.state, 7)
        self.assertEqual([Path(item["archive"]).is_file() for item in items], [False, False, False, True])

    def revisions(self, engine, count):
        items = [engine.handoff(self.read("codex"), "claude")]
        for n in range(count - 1):
            items.append(engine.handoff(self.grow("codex", "Turn {}.".format(n)), "claude"))
        self.assertEqual(len({i["source_revision"] for i in items}), count)
        return items

    def gone(self, item):
        return not Path(item["context"]).parent.exists() and not Path(item["archive"]).exists()

    def test_an_active_conversation_is_thinned_inside_the_retention_window(self):
        # A long session is re-snapshotted every few minutes; keeping every copy for the whole
        # window let one conversation fill a disk. Past the settle hour, one per route per bucket stays.
        engine = self.engine()
        items = self.revisions(engine, 4)
        base = (int(time.time()) // THIN_BUCKET_SECONDS - 8) * THIN_BUCKET_SECONDS + 100
        for offset, item in zip((0, 60, 120, 3 * 3600), items):
            stamp_transfer(item, base + offset)
        report = prune(engine.store, self.state, 7, now=base + 2 * DAY)
        self.assertTrue(all(self.gone(i) for i in items[:3]), "older copies in the same bucket are removed")
        self.assertTrue(Path(items[3]["archive"]).is_file())
        self.assertTrue(engine.complete(engine.store.transfer(items[3]["id"])), "the newest transfer stays complete")
        self.assertEqual(report["archives_removed"], 3)

    def test_each_bucket_keeps_its_newest_copy(self):
        engine = self.engine()
        items = self.revisions(engine, 3)
        base = (int(time.time()) // THIN_BUCKET_SECONDS - 8) * THIN_BUCKET_SECONDS + 100
        for offset, item in zip((0, THIN_BUCKET_SECONDS, THIN_BUCKET_SECONDS + 60), items):
            stamp_transfer(item, base + offset)
        prune(engine.store, self.state, 7, now=base + DAY)
        self.assertFalse(self.gone(items[0]), "the only copy in the earlier bucket stays")
        self.assertTrue(self.gone(items[1]))
        self.assertFalse(self.gone(items[2]))

    def test_the_settle_hour_is_never_thinned(self):
        engine = self.engine()
        items = self.revisions(engine, 3)
        now = time.time()
        for offset, item in zip((300, 200, 100), items):
            stamp_transfer(item, now - offset)
        report = prune(engine.store, self.state, 7, now=now)
        self.assertLess(300, SETTLE_SECONDS)
        self.assertEqual((report["handoffs_removed"], report["archives_removed"]), (0, 0))

    def test_automatic_prune_is_hourly(self):
        self.assertLessEqual(PRUNE_INTERVAL_SECONDS, 3600)
        store = self.engine().store
        mark_pruned(store, now=time.time() - PRUNE_INTERVAL_SECONDS - 1)
        self.assertTrue(due(store))

    def test_sync_writes_nothing_when_the_disk_is_nearly_full(self):
        engine = self.engine()
        with mock.patch.object(engine_module, "free_bytes", return_value=10 ** 9):
            self.assertEqual(engine.sync(destination="claude"), [])
        self.assertTrue(any("low disk space" in e for e in engine.errors))
        self.assertFalse(any((self.state / "handoffs").glob("*")) if (self.state / "handoffs").exists() else False)
        engine.config["min_free_gb"] = 0
        with mock.patch.object(engine_module, "free_bytes", return_value=0):
            self.assertTrue(engine.sync(destination="claude"), "min_free_gb: 0 disables the guard")
        self.assertEqual(engine_module.min_free_bytes({}), 5 * 10 ** 9)
        self.assertEqual(engine_module.min_free_bytes({"min_free_gb": 12}), 12 * 10 ** 9)

    def test_dry_run_reports_and_removes_nothing(self):
        engine = self.engine()
        first, second = self.two_revisions(engine)
        age_transfer(self.state, first, 30)
        report = prune(engine.store, self.state, 7, dry_run=True)
        self.assertEqual((report["handoffs_removed"], report["archives_removed"]), (1, 1))
        self.assertTrue(Path(first["archive"]).is_file() and Path(first["context"]).is_file())

    def test_negative_retention_is_refused(self):
        with self.assertRaises(ValueError):
            prune(self.engine().store, self.state, -1)

    def test_retention_config(self):
        self.assertEqual(retention_from({}), DEFAULT_RETENTION_DAYS)
        self.assertEqual(retention_from({"retention_days": 14}), 14)
        for disabled in (0, None, False, -3):
            self.assertIsNone(retention_from({"retention_days": disabled}))

    def test_automatic_prune_runs_at_most_daily_and_never_fails_the_sync(self):
        engine = self.engine()
        args = types.SimpleNamespace(dry_run=False, verbose=False, json=False)
        calls = []
        with mock.patch.object(cli, "prune", side_effect=lambda *a, **k: calls.append(a) or
                               {"handoffs_removed": 0, "archives_removed": 0, "bytes_freed": 0}):
            cli.auto_prune(engine, self.state, {}, args)
            cli.auto_prune(engine, self.state, {}, args)
        self.assertEqual(len(calls), 1, "a second run inside the interval does not prune again")
        self.assertFalse(due(engine.store))
        mark_pruned(engine.store, now=time.time() - 2 * DAY)
        stderr = io.StringIO()
        with mock.patch.object(cli, "prune", side_effect=OSError("disk went away")), contextlib.redirect_stderr(stderr):
            cli.auto_prune(engine, self.state, {}, args)
        self.assertIn("prune skipped", stderr.getvalue())
        with mock.patch.object(cli, "prune", side_effect=AssertionError("disabled")):
            cli.auto_prune(engine, self.state, {"retention_days": 0}, args)
            cli.auto_prune(engine, self.state, {}, types.SimpleNamespace(dry_run=True, verbose=False, json=False))

    def locked(self, *names):
        """Path.unlink, refusing files whose name ends in one of names (open in another program)."""
        original = Path.unlink

        def unlink(path, *args, **kwargs):
            if path.name.endswith(names):
                raise PermissionError("in use: " + path.name)
            return original(path, *args, **kwargs)
        return mock.patch.object(Path, "unlink", unlink)

    def test_a_file_that_cannot_be_removed_does_not_stop_the_rest(self):
        """#191"""
        engine = self.engine()
        items = self.revisions(engine, 4)
        for item in items:
            age_transfer(self.state, item, 30)
        blob = self.state / "archives" / "blobs" / ("0" * 64 + ".png")
        blob.parent.mkdir()
        blob.write_bytes(b"unreferenced")
        age([blob], 30)
        json_locked, md_locked = Path(items[0]["archive"]), Path(items[1]["archive"]).with_suffix(".md")
        with self.locked(json_locked.name, md_locked.name, blob.name):
            report = prune(engine.store, self.state, 7)
        self.assertEqual((report["archives_removed"], report["blobs_removed"]), (1, 0))
        self.assertTrue(self.gone(items[2]), "the other snapshots are removed")
        self.assertTrue(json_locked.is_file() and md_locked.is_file() and blob.is_file())
        report = prune(engine.store, self.state, 7)
        self.assertEqual((report["archives_removed"], report["blobs_removed"]), (2, 1), "the next prune finds them again")
        self.assertFalse(json_locked.exists() or md_locked.exists() or blob.exists())

    def test_a_dry_run_reports_the_bytes_a_real_run_frees(self):
        """#194: a transcript is one file linked into its archive and handoff folders."""
        engine = self.engine()
        items = self.revisions(engine, 3)
        items.append(engine.handoff(self.read("codex"), "muse"))
        partial = Path(items[0]["context"]).with_name(TEMPORARY_PREFIX + "killed")
        partial.write_bytes(b"partial")
        for item in items:
            age_transfer(self.state, item, 30)
        expected = prune(engine.store, self.state, 7, dry_run=True)
        actual = prune(engine.store, self.state, 7)
        self.assertGreater(actual["archives_removed"], 0)
        self.assertFalse(partial.exists(), "it went with its handoff folder")
        self.assertEqual({k: v for k, v in expected.items() if k != "dry_run"}, {k: v for k, v in actual.items() if k != "dry_run"})

    def test_an_injected_context_stays_while_its_session_is_active(self):
        """#193"""
        engine = self.engine()
        engine.scan(days=None)  # the injected session is in the index
        injected = engine.handoff(self.read("codex"), "agy", mode="context")
        session = self.read("agy")
        engine.store.db.execute("INSERT INTO metadata VALUES (?, ?)", ("binding:agy:" + session.native_id, injected["id"]))
        engine.store.db.commit()
        newer = engine.handoff(self.grow("codex", "Much later."), "agy", mode="context")
        bucket = (time.time() - 5 * 3600) // THIN_BUCKET_SECONDS * THIN_BUCKET_SECONDS
        stamp_transfer(injected, bucket - 2)
        stamp_transfer(newer, bucket - 1)
        age([session.source_path], 0)
        prune(engine.store, self.state, 3)
        self.assertFalse(self.gone(injected), "the agent was told to read this archive")
        age([session.source_path], 30)
        prune(engine.store, self.state, 3)
        self.assertTrue(self.gone(injected))

    def test_files_of_an_interrupted_write_are_removed_once_settled(self):
        """#211"""
        engine = self.engine()
        item = self.revisions(engine, 1)[0]
        pointer = next((self.state / "inbox").glob("*/*/latest.json"))
        folders = [self.state, Path(item["archive"]).parent, Path(item["context"]).parent, pointer.parent]
        old = [folder / (TEMPORARY_PREFIX + "old") for folder in folders]
        new = [folder / (TEMPORARY_PREFIX + "new") for folder in folders]
        for path in old + new:
            path.write_bytes(b"partial")
        age(old, 1)
        self.assertEqual(prune(engine.store, self.state, 7, dry_run=True)["temporary_files_removed"], len(old))
        self.assertTrue(all(path.exists() for path in old))
        report = prune(engine.store, self.state, 7)
        self.assertEqual((report["temporary_files_removed"], report["bytes_freed"]), (len(old), 7 * len(old)))
        self.assertFalse(any(path.exists() for path in old))
        self.assertTrue(all(path.exists() for path in new), "a write in progress is left alone")

    def test_prune_is_a_command(self):
        self.assertEqual(cli.legacy_arguments(["prune", "--keep-days", "3"])[0], "prune")
        args = cli.parser().parse_args(["prune", "--keep-days", "3"])
        self.assertEqual((args.command, args.keep_days), ("prune", 3.0))


class CodexCopiesWithoutTheLock(Workspace):
    """#188: superseded Codex imports are deleted after the sync lock is released."""

    def setUp(self):
        super().setUp()
        self.live = self.engine()
        self.first = self.live.handoff(self.read("claude"), "codex")
        self.append(self.paths["claude"], {"type": "user", "uuid": "later", "parentUuid": self.last_uuid(), "cwd": str(self.project),
                                           "timestamp": "2026-10-15T12:00:00Z", "message": {"role": "user", "content": "One more thing."}})
        self.second = self.live.handoff(self.read("claude"), "codex")
        self.assertNotEqual(self.first["target"], self.second["target"])
        for item in (self.first, self.second):
            stamp_transfer(item, time.time() - 2 * 3600)
        self.deleted = []

    def last_uuid(self):
        return read_records(self.paths["claude"])[0][-1]["uuid"]

    def collect(self):
        copies = []
        report = prune(self.live.store, self.state, 7, codex_copies=copies)
        self.assertEqual(report["native_copies_removed"], 0)
        self.assertEqual([str(copy[0]) for copy in copies], [self.first["target"]])
        return copies, report

    def delete(self, destination, native_id, path):
        self.deleted.append(native_id)
        os.unlink(str(path))
        return True

    def test_the_lock_is_free_during_the_deletes(self):
        def delete(*args):
            with single_flight(self.state):
                return self.delete(*args)
        args = types.SimpleNamespace(dry_run=False, verbose=True, json=False)
        with single_flight(self.state), mock.patch.object(cli, "codex_delete", return_value=delete):
            finish = cli.auto_prune(self.live, self.state, {}, args)
        self.assertEqual(self.deleted, [])
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            finish()
        self.assertEqual(self.deleted, [self.first["native_id"]])
        self.assertIn("1 superseded import(s)", stderr.getvalue())

    def test_an_unchanged_superseded_copy_is_deleted_and_counted(self):
        copies, report = self.collect()
        delete_codex_copies(self.state, copies, self.delete, report)
        self.assertEqual(self.deleted, [self.first["native_id"]])
        self.assertEqual(report["native_copies_removed"], 1)
        self.assertGreater(report["native_bytes_freed"], 0)

    def test_a_copy_continued_after_the_prune_is_kept(self):
        copies, report = self.collect()
        self.append(Path(self.first["target"]), {"type": "event_msg", "payload": {"type": "user_message", "message": "continue"}})
        delete_codex_copies(self.state, copies, self.delete, report)
        self.assertEqual((self.deleted, report["native_copies_removed"]), ([], 0))
        # The same, where the file keeps its old time and size.
        copies[0] = (copies[0][0], Path(self.first["target"]).stat()) + copies[0][2:]
        delete_codex_copies(self.state, copies, self.delete, report)
        self.assertEqual(self.deleted, [])

    def test_a_revision_that_became_the_newest_again_is_kept(self):
        copies, report = self.collect()
        self.live.store.save_transfer(self.live.store.transfer(self.first["id"]))  # the source returned to it
        delete_codex_copies(self.state, copies, self.delete, report)
        self.assertEqual(self.deleted, [])

    def test_nothing_is_deleted_when_the_index_is_gone(self):
        copies, report = self.collect()
        self.live.close()
        (self.state / "sessions.sqlite3").unlink()  # uninstalled with --purge meanwhile
        delete_codex_copies(self.state, copies, self.delete, report)
        self.assertEqual(self.deleted, [])
        self.assertFalse((self.state / "sessions.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
