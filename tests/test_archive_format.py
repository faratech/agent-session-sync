import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import base64
import contextlib
import hashlib
import io
import json
import os
import random
import sys
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

import agent_session_sync.blobs as blobs_module
import agent_session_sync.engine as engine_module
import agent_session_sync.io as sync_io
from test_blobs import BlobWorkspace, data_url, png
from test_prune import age, age_transfer
from test_sync import IDS
from agent_session_sync.adapters import SessionRef
from agent_session_sync.blobs import (MIN_BLOB_CHARS, MIN_TEXT_CHARS, archive_bytes, compact_archives, internalize, output_text,
                                      read_archive, references_from_file)
from agent_session_sync.cli import main
from agent_session_sync.io import Streamed, SyncError, atomic_share, atomic_write, digest, json_bytes, loads, read_records
from agent_session_sync.model import Event, Session, markdown
from agent_session_sync.prune import prune
from agent_session_sync.store import decode_document

OUTPUT = "tests/test_login.py::test_redirect PASSED\n" * 40


def version_2(session):
    """The archive releases 2.2.0 and 2.3.0 wrote, and its blobs: only data:image/ strings are moved."""
    document, entries, blobs = session.to_dict(), [], {}

    def walk(value, path):
        if isinstance(value, dict):
            return {key: walk(item, path + [key]) for key, item in value.items()}
        if isinstance(value, list):
            return [walk(item, path + [index]) for index, item in enumerate(value)]
        if not isinstance(value, str) or len(value) < MIN_BLOB_CHARS or not value.startswith("data:image/png;base64,"):
            return value
        prefix, payload = value[:22], value[22:]
        raw = base64.b64decode(payload)
        sha = hashlib.sha256(raw).hexdigest()
        blobs[sha + ".png"] = raw
        entries.append({"path": path, "file": "../blobs/{}.png".format(sha), "prefix": prefix, "sha256": sha})
        return entries[-1]["file"]
    document = walk(document, [])
    return json_bytes(dict(document, archive_version=2, blobs=entries)), blobs


class FormatWorkspace(BlobWorkspace):
    def result(self, output, call="long", name="codex"):
        """A session of the harness with one more tool result, as it records one."""
        if name == "codex":
            self.append(self.paths[name], {"timestamp": "2026-10-15T12:00:00Z", "type": "response_item",
                                           "payload": {"type": "function_call_output", "call_id": call, "output": output}})
        else:
            records, _, _ = read_records(self.paths[name])
            parent = next(r["uuid"] for r in reversed(records) if r.get("uuid"))
            self.append(self.paths[name], {"type": "user", "uuid": call, "parentUuid": parent, "cwd": str(self.project),
                                           "sessionId": IDS[name], "timestamp": "2026-10-15T12:00:00Z",
                                           "message": {"role": "user", "content": [
                                               {"type": "tool_result", "tool_use_id": call, "content": output}]}})
        return self.read(name)

    def older_archive(self, session):
        """A version 2 archive of the session where sync looks for it."""
        archive = self.engine().archive_path(session)
        data, blobs = version_2(session)
        (archive.parent.parent / "blobs").mkdir(parents=True, exist_ok=True)
        archive.parent.mkdir(exist_ok=True)
        archive.write_bytes(data)
        for name, raw in blobs.items():
            (archive.parent.parent / "blobs" / name).write_bytes(raw)
        return archive, data

    def restored(self, session):
        content, blobs = archive_bytes(session)
        archive = self.base / "elsewhere" / "conversation" / "revision.json"
        archive.parent.mkdir(parents=True, exist_ok=True)
        archive.write_bytes(b"".join(content))
        for name, blob in blobs.items():
            blobs_module.write_blob(archive.parent.parent / "blobs" / name, blob)
        return json.loads(archive.read_bytes()), Session.from_dict(read_archive(archive))

    def files(self):
        return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in (self.state / "archives").rglob("*") if p.is_file()}

    def run_cli(self, *arguments):
        config = self.base / "config.json"
        config.write_bytes(json_bytes({"harnesses": {i.harness: {"home": i.home, "executable": sys.executable} for i in self.installations}}))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--state-dir", str(self.state), "--config", str(config)] + list(arguments)), 0)
        return output.getvalue()

    def continued(self, engine, item):
        target = Path(item["target"])
        records, _, _ = read_records(target)
        self.append(target, {"type": "user", "uuid": "continued", "parentUuid": records[-1]["uuid"],
                             "cwd": str(self.project), "timestamp": "2026-10-15T13:00:00Z",
                             "message": {"role": "user", "content": "Continue."}})
        return engine.lineage(self.adapters["claude"].read(SessionRef(item["native_id"], str(target))))


class ImageBlockTests(FormatWorkspace):
    """#195: Claude's base64 image blocks are stored once too."""

    def block(self, raw, media="image/png"):
        return {"type": "image", "source": {"type": "base64", "media_type": media, "data": base64.b64encode(raw).decode("ascii")}}

    def test_claude_image_blocks_are_stored_once_and_restored_exactly(self):
        engine = self.engine()
        shot, photo = png("shot"), b"\xff\xd8\xff" + png("photo")
        first = self.result([{"type": "text", "text": "one"}, self.block(shot)], "call-1", "claude")
        engine.handoff(first, "codex")
        self.append(self.paths["claude"], {"type": "user", "uuid": "pasted", "parentUuid": "call-1", "cwd": str(self.project),
                                           "sessionId": IDS["claude"], "timestamp": "2026-10-15T12:01:00Z",
                                           "message": {"role": "user", "content": [self.block(photo, "image/jpeg"),
                                                                                       {"type": "text", "text": "Like this"}]}})
        second = self.read("claude")
        item = engine.handoff(second, "codex")
        names = [hashlib.sha256(shot).hexdigest() + ".png", hashlib.sha256(photo).hexdigest() + ".jpg"]
        self.assertEqual(self.blobs(), sorted(names), "both snapshots share the first image")
        folder = self.state / "archives" / "blobs"
        self.assertEqual([(folder / name).read_bytes() for name in names], [shot, photo])
        archive = Path(item["archive"])
        stored = json.loads(archive.read_bytes())
        self.assertLess(archive.stat().st_size, MIN_BLOB_CHARS)
        self.assertEqual(stored["archive_version"], 3)
        self.assertEqual([entry["prefix"] for entry in stored["blobs"]], ["", ""])
        for entry in stored["blobs"]:
            node = stored
            for step in entry["path"]:
                node = node[step]
            self.assertEqual(node, entry["file"])
        self.assertEqual(read_archive(archive), second.to_dict())
        self.assertEqual(references_from_file(archive), set(names))

    def test_the_same_image_in_both_spellings_is_one_blob(self):
        raw = png("both")
        session = self.read("claude")
        session.events.append(Event("a", "attachment", "image", data=self.block(raw)))
        session.events.append(Event("b", "attachment", "image", data={"reference": data_url(raw)}))
        stored, restored = self.restored(session)
        self.assertEqual(len({entry["file"] for entry in stored["blobs"]}), 1)
        self.assertEqual(len(stored["blobs"]), 2)
        self.assertEqual(restored, session)

    def test_only_images_that_can_be_restored_exactly_are_moved(self):
        session = self.read("claude")
        plain = base64.b64encode(png("odd")).decode("ascii")
        for data in ({"type": "base64", "media_type": "image/png", "data": plain[:80] + "\n" + plain[80:]},   # wrapped lines
                     {"type": "base64", "media_type": "image/png", "data": "not base64 " * 10000},
                     {"type": "base64", "media_type": "application/x-unknown", "data": plain},
                     {"type": "base64", "media_type": ["image/png"], "data": plain},
                     {"type": "other", "media_type": "image/png", "data": plain},
                     {"type": "base64", "media_type": "image/png", "other": plain}):
            session.events.append(Event(str(len(session.events)), "attachment", "image", data={"source": data}))
        self.assertEqual(b"".join(archive_bytes(session)[0]), json_bytes(session.to_dict()), "nothing to move: version 1")


class ToolTextTests(FormatWorkspace):
    """#196: a tool result's text is left out of the archive where its data gives exactly that text."""

    def test_text_is_left_out_and_found_in_the_data(self):
        engine = self.engine()
        for output in (OUTPUT, [{"type": "input_text", "text": OUTPUT}, {"type": "input_text", "text": "exit code 0"}]):
            with self.subTest(output=type(output).__name__):
                session = self.result(output, call=type(output).__name__)
                item = engine.handoff(session, "claude")
                raw = Path(item["archive"]).read_bytes()
                stored = json.loads(raw)
                event = stored["events"][-1]
                self.assertEqual(stored["archive_version"], 3)
                self.assertNotIn("text", event)
                self.assertEqual(event["text_from"], "data.output")
                self.assertEqual(event["data"]["output"], output, "an agent that opens the archive finds the output there")
                self.assertEqual(read_archive(item["archive"]), session.to_dict())
                self.assertEqual(Path(item["archive"]).with_suffix(".md").read_bytes(), markdown(session).encode("utf-8"))
                self.assertIn(OUTPUT, markdown(Session.from_dict(read_archive(item["archive"]))))

    def test_what_every_parser_makes_of_a_long_result_is_restored(self):
        """The rule is fixed, but it has to fit the parsers' own texts to be of use."""
        claude = self.result([{"type": "text", "text": OUTPUT}, {"type": "image", "source": {"type": "url", "url": "x"}},
                              {"type": "text", "text": "the end"}], name="claude")
        self.append(self.paths["copilot"], {"type": "tool.execution_complete", "id": "long", "timestamp": "2026-10-15T12:00:00Z",
                                            "data": {"toolCallId": "c", "success": True, "result": {"content": OUTPUT, "detailedContent": "x"}}})
        for session in (claude, self.result(OUTPUT), self.read("copilot")):
            with self.subTest(harness=session.harness):
                self.assertEqual(session.events[-1].kind, "tool_result")
                stored, restored = self.restored(session)
                self.assertEqual(stored["events"][-1].get("text_from"), "data.output")
                self.assertEqual(restored, session)

    def test_a_text_the_data_does_not_give_exactly_is_stored(self):
        base = self.read("codex")
        for data in ({}, {"output": OUTPUT + " "}, {"output": [OUTPUT, OUTPUT]}, {"output": None}, {"output": {"text": OUTPUT}},
                     {"output": [{"type": "text", "text": 7}]}, {"output": {"type": "text", "text": None}}, {"result": OUTPUT}):
            with self.subTest(data=str(data)[:40]):
                session = Session.from_dict(base.to_dict())
                session.events.append(Event("kept", "tool_result", OUTPUT, data=data))
                stored, restored = self.restored(session)
                self.assertEqual(stored["events"][-1]["text"], OUTPUT)
                self.assertNotIn("archive_version", stored)
                self.assertEqual(restored, session)
        # Only a result's text is a copy: a prompt that happens to equal its data keeps its own.
        base.events.append(Event("prompt", "user", OUTPUT, data={"output": OUTPUT}))
        self.assertEqual(self.restored(base)[0]["events"][-1]["text"], OUTPUT)

    def test_a_short_text_stays(self):
        for length, version in ((MIN_TEXT_CHARS - 1, None), (MIN_TEXT_CHARS, 3)):
            session = self.read("codex")
            session.events.append(Event("short", "tool_result", "x" * length, data={"output": "x" * length}))
            stored, restored = self.restored(session)
            self.assertEqual(stored.get("archive_version"), version)
            self.assertEqual(restored, session)

    def test_the_rule_of_version_3_never_changes(self):
        """Archives on disk depend on these results. Another rule needs another archive version."""
        for value, expected in (("plain", "plain"), ("", ""), (None, ""), (5, ""), ([], ""), ({}, ""),
                                (["a", "", "b", 3, None, ["c"]], "a\nb"),
                                ([{"type": "text", "text": "a"}, {"type": "input_text", "text": ""}, {"type": "output_text", "text": "b"}], "a\nb"),
                                ([{"kind": "text", "text": "a"}, {"type": "image", "source": {}}, {"content": "b"}], "a\nb"),
                                ({"content": [{"type": "text", "text": "a"}, {"content": ["b", "c"]}], "text": "no"}, "a\nb\nc"),
                                ({"type": "text", "text": 5}, ""), ({"type": "text"}, "")):
            with self.subTest(value=value):
                self.assertEqual(output_text(value), expected)
        nested = "deep"
        for _ in range(3000):
            nested = {"content": nested}
        self.assertEqual(output_text(nested), "", "it ends at a fixed depth, whatever the recursion limit is")
        document = {"archive_version": 3, "blobs": [], "schema_version": 1, "harness": "codex", "native_id": "n", "workspace": "",
                    "events": [{"id": "1", "kind": "tool_result", "text_from": "data.output", "data": {"output": ["a", {"content": "b"}]}},
                               {"id": "2", "kind": "assistant", "text": "Done."}, {"id": "3", "kind": "tool_call"}]}
        self.assertEqual([e.text for e in Session.from_dict(internalize(document, "x")).events], ["a\nb", "Done.", ""])

    def test_a_reader_written_from_the_readme_finds_the_same_text(self):
        """The README is all that other readers have. This one follows it, not output_text()."""
        def text(value, around=0):
            if isinstance(value, str):
                return value
            if around == 16 or not isinstance(value, (list, dict)):
                return ""
            if isinstance(value, list):
                return "\n".join(filter(None, [text(item, around + 1) for item in value if isinstance(item, (str, dict))]))
            if (value["type"] if "type" in value else value.get("kind")) in ("text", "input_text", "output_text"):
                return value["text"] if isinstance(value.get("text"), str) else ""
            return text(value.get("content"), around + 1)

        def nested(levels, value):
            for _ in range(levels):
                value = {"content": value}
            return value
        long, base = "x" * MIN_TEXT_CHARS, self.read("codex")
        block = {"type": "text", "text": long}
        for value in ([["skipped" * 10], long], [{"kind": "text", "text": long}], [{"type": None, "kind": "text", "text": "no", "content": long}],
                      nested(15, block), nested(16, block), nested(16, long), nested(17, long), nested(15, [block]), nested(14, [block, 5])):
            with self.subTest(value=str(value)[-60:]):
                self.assertEqual(output_text(value), text(value))
                session = Session.from_dict(base.to_dict())
                session.events.append(Event("last", "tool_result", output_text(value), data={"output": value}))
                stored, restored = self.restored(session)
                self.assertEqual(restored, session)
                event = stored["events"][-1]
                self.assertEqual(text(event["data"]["output"]) if "text_from" in event else event["text"], session.events[-1].text)
        readme = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")
        section = readme.split("### Archive format\n")[1].split("\n### ")[0]
        for part in ("`type` (or `kind`, if it has no `type`)", "`content`", "Items other than strings and objects are skipped", "inside 16 others"):
            self.assertIn(part, section)

    def test_random_sessions_are_restored_exactly(self):
        rng = random.Random(196)

        def text():
            return "".join(rng.choice("ab é漢😀\n\"\\\u2028\x7f") for _ in range(rng.choice((0, 3, 70, 200))))

        def value(depth=0):
            kind = rng.randrange(9 if depth < 4 else 4)
            if kind < 4:
                return (text(), rng.choice((None, True, 1.5, 7)), "", text())[kind]
            if kind < 6:
                return [value(depth + 1) for _ in range(rng.randrange(4))]
            return dict(rng.sample([("type", rng.choice(("text", "input_text", "image"))), ("kind", "text"), ("text", value(depth + 1)),
                                    ("content", value(depth + 1)), ("ünï\n", text())], rng.randrange(1, 5)))
        left_out = 0
        for _ in range(150):
            session = Session("codex", "n", text(), [], title=text() or "t", issues=[text()])
            for number in range(rng.randrange(6)):
                output = value()
                session.events.append(Event(str(number), rng.choice(("tool_result", "tool_result", "user")),
                                            output_text(output) if rng.random() < .8 else text(), data={"output": output}))
            stored, restored = self.restored(session)
            self.assertEqual(restored, session)
            self.assertEqual(restored.revision, session.revision)
            left_out += sum("text_from" in event for event in stored["events"])
        self.assertGreater(left_out, 20)

    def test_an_invalid_reference_is_an_error(self):
        document = json.loads(b"".join(archive_bytes(self.result(OUTPUT))[0]))
        for change in ({"text_from": "data.other"}, {"text_from": None}, {"text": "both"}, {"data": {}}, {"data": []}):
            with self.subTest(change=change):
                broken = json.loads(json.dumps(document))
                broken["events"][-1].update(change)
                with self.assertRaisesRegex(SyncError, "text reference is invalid"):
                    internalize(broken, "archive.json")


class OtherVersionTests(FormatWorkspace):
    def test_a_version_2_archive_is_read_and_kept(self):
        engine = self.engine()
        self.result(OUTPUT)
        session = self.screenshot("codex", png("kept"), "shot")
        archive, data = self.older_archive(session)
        self.assertEqual(read_archive(archive), session.to_dict())
        self.assertEqual(references_from_file(archive), set(self.blobs()))
        item = engine.handoff(session, "claude")
        self.assertEqual(archive.read_bytes(), data, "an existing archive of this revision is not rewritten")
        self.assertEqual(self.continued(engine, item).events[:len(session.events)], session.events)
        self.run_cli("import", str(archive))
        imported = [s for s in self.engine().scan(days=None) if s.provenance.get("portable_import")]
        self.assertEqual([s.events for s in imported], [session.events])

    def test_a_lost_image_of_a_version_2_archive_is_written_again(self):
        """The session being handed off has the image, so its archive must not block every handoff of it."""
        first, second = png("in version 2"), png("in version 3 only")
        session = self.result([{"type": "input_image", "image_url": data_url(first)},
                               {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                            "data": base64.b64encode(second).decode("ascii")}}], name="claude")
        archive, data = self.older_archive(session)
        name, = self.blobs()
        blob = self.state / "archives" / "blobs" / name
        for damage in (blob.unlink, lambda: blob.write_bytes(first[:100])):
            damage()
            with self.assertRaisesRegex(SyncError, "archive blob (missing|is corrupt)"):
                read_archive(archive)
            engine = self.engine()
            engine.store.db.execute("DELETE FROM transfers")
            self.assertEqual((len(engine.sync(source="claude", days=None)), engine.errors), (4, []))
            self.assertEqual(blob.read_bytes(), first)
            self.assertEqual(self.blobs(), [name], "only the images this archive names")
            self.assertEqual(archive.read_bytes(), data)
            self.assertEqual(read_archive(archive), session.to_dict())

    def test_a_continuation_of_an_archive_of_a_newer_version_is_an_error(self):
        """Not a handoff to every harness with the shortened context as its whole history."""
        engine = self.engine()
        session = self.result(OUTPUT)
        item = engine.handoff(session, "claude")
        archive = Path(item["archive"])
        known = archive.read_bytes()
        archive.write_bytes(known.replace(b'"archive_version": 3', b'"archive_version": 4'))
        with self.assertRaisesRegex(SyncError, "unsupported archive version: 4"):
            self.continued(engine, item)
        continuation = "claude:default:" + item["native_id"]
        self.assertNotIn(continuation, [result["source_key"] for result in engine.sync(source="claude", days=None)])
        error, = [error for error in engine.errors if error.startswith(item["target"])]
        self.assertIn("unsupported archive version: 4; update agent-session-sync", error)
        archive.write_bytes(known)
        engine = self.engine()
        results = [result for result in engine.sync(source="claude", days=None) if result["source_key"] == continuation]
        self.assertEqual((len(results), engine.errors), (4, []))
        events = Session.from_dict(read_archive(results[0]["archive"])).events
        self.assertEqual(events[:len(session.events)], session.events)
        self.assertEqual(events[-1].text, "Continue.")

    def test_a_continuation_is_rebuilt_from_a_version_3_parent(self):
        engine = self.engine()
        session = self.result(OUTPUT)
        item = engine.handoff(session, "claude")
        self.assertIn(b"text_from", Path(item["archive"]).read_bytes())
        self.assertEqual(self.continued(engine, item).events[:len(session.events)], session.events)

    def test_exports_stay_version_1_and_archives_can_be_imported(self):
        self.result([{"type": "input_text", "text": OUTPUT}, {"type": "input_image", "image_url": data_url(png("export"))}])
        session, = self.engine().scan(harness="codex", days=None)  # its paths are resolved, as in the export
        session.source_path = os.path.realpath(session.source_path)
        item = self.engine().handoff(session, "claude")
        exported = self.run_cli("export", IDS["codex"], "--format", "json")
        self.assertEqual(exported.encode("utf-8"), json_bytes(session.to_dict()), "older releases import this")
        self.run_cli("import", item["archive"])
        imported = [s for s in self.engine().scan(days=None) if s.provenance.get("portable_import")]
        self.assertEqual([s.events for s in imported], [session.events])
        self.assertEqual(imported[0].revision, Session.from_dict(read_archive(self.engine().archive_path(imported[0]))).revision)

    def test_a_version_this_release_does_not_know_is_refused_and_left_alone(self):
        engine = self.engine()
        session = self.screenshot("codex", png("newer"), "shot")
        item = engine.handoff(session, "claude")
        archive = Path(item["archive"])
        known = archive.read_bytes()
        archive.write_bytes(known.replace(b'"archive_version": 3', b'"archive_version": "three"'))
        with self.assertRaisesRegex(ValueError, "unsupported archive version"):
            references_from_file(archive)
        archive.write_bytes(known.replace(b'"archive_version": 3', b'"archive_version": 4'))
        age_transfer(self.state, item, 30)
        age([self.state / "archives" / "blobs" / name for name in self.blobs()], 30)
        before = self.files()
        with self.assertRaisesRegex(SyncError, "unsupported archive version: 4"):
            read_archive(archive)
        with self.assertRaisesRegex(SyncError, "unsupported archive version: 4"):
            engine.handoff(session, "muse")
        # Such a version may name its blobs in a way this release does not see.
        stray = self.state / "archives" / "blobs" / ("e" * 64 + ".png")
        stray.write_bytes(b"x")
        age([stray], 30)
        self.assertEqual(prune(engine.store, self.state, 7)["blobs_removed"], 0)
        stray.unlink()
        self.assertEqual(compact_archives(self.state)["archives_converted"], 0)
        self.assertEqual(self.files(), before)

    def test_compact_store_converts_versions_1_and_2(self):
        engine = self.engine()
        first = self.result(OUTPUT)
        first.events[-1].data["score"] = float("nan")
        old = engine.archive_path(first)
        old.parent.mkdir(parents=True)
        old.write_bytes(json_bytes(first.to_dict()))
        second = self.screenshot("codex", png("compact"), "shot")
        newer, _ = self.older_archive(second)
        lost = newer.with_name("a" * 64 + ".json")
        lost.write_bytes(newer.read_bytes().replace(self.blobs()[0][:64].encode(), b"0" * 64))
        age([old, newer], 2)
        before = self.files()
        self.assertEqual(compact_archives(self.state, dry_run=True)["archives_converted"], 2)
        self.assertEqual(self.files(), before)
        report = compact_archives(self.state)
        self.assertEqual((report["archives_converted"], report["blobs_written"]), (2, 0))
        self.assertEqual(report["archive_bytes_after"], old.stat().st_size + newer.stat().st_size)
        self.assertLess(report["archive_bytes_after"], report["archive_bytes_before"])
        for archive, session in ((old, first), (newer, second)):
            self.assertEqual(json.loads(archive.read_bytes())["archive_version"], 3)
            self.assertEqual(json_bytes(read_archive(archive)), json_bytes(session.to_dict()))
            self.assertEqual(archive.stat().st_mtime_ns, before[str(archive)][1], "prune orders snapshots by modification time")
        self.assertEqual(lost.read_bytes(), before[str(lost)][0], "one that cannot be read stays as it is")
        self.assertEqual(compact_archives(self.state)["archives_converted"], 0)
        self.assertIn("Converted 0 archive(s)", self.run_cli("prune", "--compact-store"))


class StreamedWriteTests(FormatWorkspace):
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
        self.result(OUTPUT)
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
        with mock.patch.object(sync_io.os, "link", side_effect=OSError("no hard links here")):
            atomic_write(source, content)
            atomic_share(source, copy, content)
        self.assertEqual((sync_io.file_sha(source), sync_io.file_sha(copy)), (content.sha, content.sha))
        self.assertEqual(copy.stat().st_size, (1 << 20) + 4)


if __name__ == "__main__":
    unittest.main()
