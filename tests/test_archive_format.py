import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import json
import os
import sys
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

import agent_session_sync.blobs as blobs_module
import agent_session_sync.engine as engine_module
import agent_session_sync.io as sync_io
from test_blobs import BlobWorkspace
from agent_session_sync.blobs import archive_bytes
from agent_session_sync.io import Streamed, SyncError, atomic_share, atomic_write, digest
from agent_session_sync.model import Event, Session
from agent_session_sync.store import decode_document


class StreamedWriteTests(BlobWorkspace):
    """#154: what a handoff writes for a long conversation is never in memory as a whole."""

    def long_session(self, megabytes):
        session = self.read("codex")
        line = "an output line of the build, which is long\n"
        for number in range(megabytes * 4):
            output = "{}\n".format(number) + line * (250000 // len(line))
            session.events.append(Event(str(number), "tool_result", output, "2026-10-15T12:00:00Z", data={"output": output}))
        return session

    def test_a_handoff_needs_little_memory_beside_the_session(self):
        engine = self.engine()
        session = self.long_session(16)
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        serialization = {}
        for work in (lambda: engine.store.remember(session, ["stamp"]), lambda: session.revision,
                     lambda: engine.apply(*engine.plan(session, "claude", _serialization=serialization)),
                     lambda: engine.apply(*engine.plan(session, "muse", _serialization=serialization))):
            before = tracemalloc.get_traced_memory()[0]
            if sys.version_info >= (3, 9):
                tracemalloc.reset_peak()
            work()
            self.assertLess(tracemalloc.get_traced_memory()[1] - before, 9 << 20, "the conversation alone has 16 MB")
        self.assertEqual(engine.store.cached(session.key, session.source_path, ["stamp"]), session.to_dict())

    def test_the_index_document_is_what_json_dumps_gives(self):
        store = self.engine().store
        for session in (self.read("codex"), self.long_session(3), Session("codex", "empty", "", [])):
            store.remember(session)
            row = store.db.execute("SELECT document FROM sessions WHERE key=?", (session.key,)).fetchone()[0]
            text = decode_document(row)
            self.assertEqual(text if isinstance(text, str) else text.decode("ascii"), json.dumps(session.to_dict()))
        self.assertEqual(store.documents, [])

    def test_all_destinations_share_one_rendering(self):
        engine = self.engine()
        with mock.patch.object(blobs_module, "session_json", wraps=blobs_module.session_json) as archive, \
                mock.patch.object(engine_module, "markdown_parts", wraps=engine_module.markdown_parts) as readable:
            results = engine.sync(source="codex", days=None)
        self.assertEqual((len(results), archive.call_count, readable.call_count), (4, 1, 1))
        self.assertEqual(os.stat(Path(results[0]["archive"]).with_suffix(".md")).st_nlink, 5)

    def test_a_session_that_cannot_be_serialized_leaves_no_trace(self):
        engine = self.engine()
        session = self.read("codex")
        session.provenance = {"plugin": "\ud83d"}
        with self.assertRaisesRegex(SyncError, "lone surrogate"):
            engine.handoff(session, "claude")
        self.assertEqual(engine.store.db.execute("SELECT count(*) FROM transfers").fetchone()[0], 0)
        self.assertFalse((self.state / "archives").exists())
        nested = []
        for _ in range(3000):
            nested = [nested]
        session.provenance = {}
        session.events.append(Event("deep", "tool_result", "x", data={"output": nested}))
        with self.assertRaisesRegex(SyncError, "nested too deeply"):
            archive_bytes(session)

    def test_an_interrupted_write_leaves_neither_a_file_nor_a_temporary_one(self):
        def pieces():
            yield b"half"
            raise OSError("no space left on device")
        path = self.base / "out" / "archive.json"
        with self.assertRaisesRegex(OSError, "no space"):
            atomic_write(path, Streamed(pieces))
        self.assertEqual(list(path.parent.iterdir()), [])

    def test_streamed_content_is_compared_before_and_after_its_digest_is_known(self):
        parts = [b"a" * 10, b"", b"b" * 10]
        path, twin = self.base / "one.json", self.base / "two.json"
        for wrong in (b"a" * 10, b"a" * 10 + b"b" * 9, b"a" * 10 + b"b" * 11, b"c" * 20, b""):
            path.write_bytes(wrong)
            content = Streamed(lambda: iter(parts))
            with self.assertRaisesRegex(SyncError, "refusing to overwrite"):
                atomic_write(path, content)
            self.assertEqual(path.read_bytes(), wrong)
            self.assertEqual(atomic_write(path, content, expected=digest(wrong)), digest(b"".join(parts)))
            self.assertEqual(path.read_bytes(), b"".join(parts))
            path.unlink()
        self.assertEqual(atomic_write(path, content), content.sha)
        if os.name != "nt":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        os.utime(path, (1, 1))
        with mock.patch.object(content, "pieces", side_effect=AssertionError("made again")):
            self.assertEqual(atomic_write(path, content), content.sha)
            atomic_share(path, twin, content)
        # A file that changed since it was last seen is read again, even when its size stayed.
        path.write_bytes(b"d" * 20)
        with self.assertRaisesRegex(SyncError, "source changed"):
            atomic_share(path, self.base / "three.json", content)

    def test_without_hard_links_the_copy_is_complete(self):
        content = Streamed(lambda: iter([b"x" * (1 << 20), b"tail"]))
        source, copy = self.base / "source.md", self.base / "copy.md"
        with mock.patch.object(sync_io.os, "link", side_effect=OSError("no hard links here")), mock.patch.object(sync_io.os, "name", "posix"):
            atomic_write(source, content)
            atomic_share(source, copy, content)
        self.assertEqual((sync_io.file_sha(source), sync_io.file_sha(copy)), (content.sha, content.sha))
        self.assertEqual(copy.stat().st_size, (1 << 20) + 4)


if __name__ == "__main__":
    unittest.main()
