"""Joined and torn records on one line, records no parser uses, and transcripts over the memory limit."""
import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import hashlib
import json
import os
import sys
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

from agent_session_sync import adapters as adapters_module, engine as engine_module, io as io_module
from agent_session_sync.adapters import INHERITED_FILES_TOO_LARGE, INHERITED_TOO_LARGE, SessionRef
from agent_session_sync.io import LEADING, SyncError, find_program, loads, read_records, zstd_available
from test_codex_rollouts import FORK, SECOND, THREAD, position
from test_review_round2 import compress, zstd_compress
from test_sync import IDS, Workspace


def compact(record):
    """A record as a harness writes it, without spaces."""
    return json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def line(kind, number, **fields):
    return compact(dict({"type": kind, "n": number}, **fields))


def claude_line(uuid, parent, role, text, cwd):
    return compact({"parentUuid": parent, "isSidechain": False, "type": role, "message": {"role": role, "content": text}, "uuid": uuid,
                    "timestamp": "2026-10-15T10:00:00Z", "cwd": str(cwd), "sessionId": IDS["claude"]})


def outcome(session):
    return (session.revision, session.source_sha, session.issues, session.provenance, session.title, [event.text for event in session.events])


class SeveralRecordsOnOneLine(Workspace):
    """#192: every complete record on a damaged line is kept, in order."""

    def read_line(self, *parts, end=b"\n" + line("user", 99) + b"\n"):
        """(numbers of the records kept from a line made of parts, issues)"""
        path = self.base / "joined.jsonl"
        path.write_bytes(line("user", 0) + b"\n" + b"".join(parts) + end)
        records, issues, _ = read_records(path)
        numbers = [record["n"] for record in records]
        self.assertEqual((numbers[0], numbers[-1:] if end.strip() else [99]), (0, [99]))
        return numbers[1:-1] if end.strip() else numbers[1:], issues

    A, B, C = (line(kind, n, message={"content": [{"type": "text", "text": 'say "{" 漢'}]}) for n, kind in enumerate(("user", "assistant", "user"), 1))

    def test_records_joined_by_nothing_spaces_or_nul_padding_are_all_kept(self):
        for glue in (b"", b" ", b"\0\0\0"):
            with self.subTest(glue=glue):
                self.assertEqual(self.read_line(self.A, glue, self.B), ([1, 2], ["two records joined on line 2 were split"]))
                self.assertEqual(self.read_line(self.A, glue, self.B, glue, self.C), ([1, 2, 3], ["3 records joined on line 2 were split"]))

    def test_only_the_fragments_between_complete_records_are_dropped(self):
        torn = "torn record at line 2 dropped; "
        for cut in (b'{"type":"x","m":"cut in te', b'{"type":"x","m":1,', b'{"type":"x","m":{"a":[1,2]', b'{"type":"x","m', b'{"type":"x","m":tr', b'{"type":"x","m":1.',
                    b'{"type":"x","m":"\\', b'{"type":"x","m":"\\u00', b'{"type":"x","m":"\xe6\xbc', b'{"type":"x","m":"func() {', b'{"type":"x",\0\0', b'\0\0\0'):
            with self.subTest(cut=cut):
                self.assertEqual(self.read_line(cut, self.B), ([2], [torn + "its complete successor was kept"]))
                self.assertEqual(self.read_line(cut, self.A, self.B, self.C), ([1, 2, 3], [torn + "the complete records beside it were kept"]))
                self.assertEqual(self.read_line(self.A, cut, self.B, b"\0", self.C)[0], [1, 2, 3])
                self.assertEqual(self.read_line(self.A, cut, self.B, cut, self.C)[0], [1, 2, 3])

    def test_a_record_cut_short_after_complete_ones_is_dropped_once_the_writer_continued(self):
        cut = b'{"type":"x","m":"cut in te'
        self.assertEqual(self.read_line(self.A, self.B, cut),
                         ([1, 2], ["two records joined on line 2 were split", "record cut short at line 2 dropped; later records were kept"]))
        self.assertEqual(self.read_line(self.A, cut), ([1], ["record cut short at line 2 dropped; later records were kept"]))
        self.assertEqual(self.read_line(cut, cut)[0], [])
        with self.assertRaisesRegex(SyncError, "invalid JSON at .*:2: Unterminated string"):
            self.read_line(self.A, cut, end=b"\n")  # nothing after it: still refused, as a line of its own is

    def test_complete_records_before_an_unfinished_last_one_are_kept(self):
        for cut in (b'{"type":"x","m":"still being wri', b'{"type":"x","m":"\xe6\xbc'):
            with self.subTest(cut=cut):
                self.assertEqual(self.read_line(self.A, self.B, cut, end=b""),
                                 ([1, 2], ["two records joined on line 2 were split", "incomplete trailing record deferred"]))
                self.assertEqual(self.read_line(cut, end=b""), ([], ["incomplete trailing record deferred"]))
                self.assertEqual(self.read_line(cut, cut, end=b""), ([], ["incomplete trailing record deferred"]))

    def test_values_nested_in_a_damaged_record_are_not_records(self):
        nested = b'{"type":"x","payload":{"n":7}'  # cut just before its last brace
        self.assertEqual(self.read_line(nested, self.B, self.C)[0], [2, 3])
        for broken in (b'{"type":"x","m":@@,"payload":{"n":7}}', b'{"type":"x","m":nope,"list":[{"n":7},{"n":8}],"t":"unfinished',
                       self.A + b"}", self.A + b" text"):
            with self.subTest(broken=broken), self.assertRaisesRegex(SyncError, "invalid JSON"):
                self.read_line(broken)

    def test_a_record_after_two_cut_ones_is_kept_although_the_second_could_hold_it(self):
        stamped = [line("user", n, timestamp="2026-10-15T10:00:00Z", message={"content": [{"type": "text", "text": "x"}]}) for n in (1, 2)]
        cut, torn = b'{"type":"x","m":"cut in te', "torn record at line 2 dropped"
        for second in (b'{"type":', b'{"type":"x","m":', b'{"type":"x","m":[', b'{"type":"x","m":{"a":[1, '):
            with self.subTest(second=second):
                for end in (b"\n" + line("user", 99) + b"\n", b"\n", b""):  # as the last line, too
                    self.assertEqual(self.read_line(cut, second, stamped[0], end=end), ([1], [torn + "; its complete successor was kept"]))
                self.assertEqual(self.read_line(self.A, cut, second, stamped[1])[0], [1, 2])
                self.assertEqual(self.read_line(cut, second, stamped[0], stamped[1])[0], [1, 2])
                self.assertEqual(self.read_line(cut, second, stamped[0], b"\0", cut, second, stamped[1])[0], [1, 2])
                # One cut alone can be a record that is still being written. It is judged as before.
                self.assertEqual(self.read_line(second, stamped[0]), ([], ["record cut short at line 2 dropped; later records were kept"]))
                self.assertEqual(self.read_line(second, stamped[0], end=b""), ([], ["incomplete trailing record deferred"]))
        # What a record does hold has no time, or not the key its record starts with. That one is dropped, and the line is not refused for it.
        for value in (b'{"n":7}', b'{"type":"text","n":7}', b'{"n":7,"timestamp":"t","message":{"content":[{"n":8}]}}'):
            for end in (b"\n" + line("user", 99) + b"\n", b"\n"):
                with self.subTest(value=value, end=end):
                    self.assertEqual(self.read_line(cut, b'{"type":"x","m":{"a":', value, end=end), ([], [torn]))
                    self.assertEqual(self.read_line(self.A, cut, b'{"type":"x","m":', value, end=end),
                                     ([1], [torn + "; the complete records beside it were kept"]))

    def test_a_line_of_fragments_alone_is_not_said_to_hold_complete_records(self):
        cut = b'{"type":"x","m":"cut in te'
        for parts in ((cut, cut), (cut, cut, cut), (b"\0\0", cut)):
            with self.subTest(parts=parts):
                self.assertEqual(self.read_line(*parts), ([], ["record cut short at line 2 dropped; later records were kept"]))

    def test_records_joined_by_commas_are_all_kept(self):
        torn, more = "torn record at line 2 dropped; ", line("user", 4)
        for comma in (b",", b", ", b" ,\0"):
            with self.subTest(comma=comma):
                # Two were kept before, with this text, which is part of the revision.
                self.assertEqual(self.read_line(self.A, comma, self.B), ([1, 2], [torn + "its complete successor was kept"]))
                self.assertEqual(self.read_line(self.A, comma, self.B, comma, self.C), ([1, 2, 3], [torn + "the complete records beside it were kept"]))
                self.assertEqual(self.read_line(comma.join((self.A, self.B, self.C, more)))[0], [1, 2, 3, 4])
                self.assertEqual(self.read_line(self.A, self.B, comma, self.C, comma, more)[0], [1, 2, 3, 4])
                self.assertEqual(self.read_line(self.A, comma, self.B, comma, b'{"type":"x","m":"cut')[0], [1, 2])
        self.assertEqual(self.read_line(b",", self.A, b",", self.B)[0], [2])  # what is before the first comma can hold both
        for broken in (self.A + b",", self.A + b"," + self.B + b"]}", self.A + b"," + self.B + b",text", b"[" + self.A + b"," + self.B + b"]"):
            with self.subTest(broken=broken), self.assertRaisesRegex(SyncError, "invalid JSON|expected object"):
                self.read_line(broken)

    def test_the_search_for_a_record_in_a_cut_one_is_bounded(self):
        deep = '{"type":' * 300
        text = deep + '{"type":"user","uuid":"u","m":"' + "x" * 10000 + '"}'
        found, _ = io_module.last_value(json.JSONDecoder(), text, 0, len(text), 1000 * len(text))
        self.assertEqual(found, (len(deep), True))
        found, work = io_module.last_value(json.JSONDecoder(), text, 0, len(text), len(text))
        self.assertIsNone(found)
        self.assertLess(work, 3 * len(text))

    def test_recovery_work_is_bounded(self):
        deep = b'{"type":' * 300 + b'{"b":1}'
        for piece in (b'{"type":"x","m":"cut', b'{"a":[' * 500, b'{"', b',{"a":' * 200 + b"1" + b"}" * 200, b'{"n":1}', b',{"n":1}',
                      b'{"type":{"b":1}', deep, b'{"type":["' + b'{"b":1},' * 1000 + b'"]'):
            for start in (b'{"type":"x",', line("user", 1), b'{"type":"cut{"type":'):
                with self.subTest(piece=piece[:20], start=start):
                    started = time.monotonic()
                    try:
                        self.read_line(start, piece * ((1 << 18) // len(piece)))
                    except (SyncError, KeyError):
                        pass
                    self.assertLess(time.monotonic() - started, 20)

    def test_a_claude_turn_joined_between_two_others_reaches_the_session(self):
        path = self.paths["claude"]
        turns = [self.claude_line("p1", None, "user", "First."), self.claude_line("p2", "p1", "assistant", "Second."), self.claude_line("p3", "p2", "user", "Third.")]
        path.write_bytes(b"".join(turns) + b"\n")
        session = self.adapters["claude"].read(SessionRef(IDS["claude"], str(path)))
        self.assertEqual([event.text for event in session.events], ["First.", "Second.", "Third."])
        self.assertEqual(session.issues, ["3 records joined on line 1 were split"])

    def claude_line(self, uuid, parent, role, text):
        return claude_line(uuid, parent, role, text, self.project)


class ClaudeRecordsNobodyUses(Workspace):
    """#163: request logs and the like are left out without decoding them, and change nothing else."""

    # Braces and field names inside their texts must not matter.
    LOGS = [compact({"type": kind, "sessionId": IDS["claude"], "content": 'if (x) { "uuid": 1, "cwd": 2 }',
                     "message": {"content": [{"type": "text", "text": "logged"}]}})
            for kind in ("api-request", "api-request-blob", "api-request-shape", "call-started", "data-flow-records",
                         "file-history-snapshot", "queue-operation")]

    def turn(self, uuid, parent, role, text):
        return claude_line(uuid, parent, role, text, self.project)

    def session(self, *lines, unused=True):
        path = self.paths["claude"]
        path.write_bytes(b"\n".join(lines) + b"\n")
        adapter = self.adapters["claude"]
        with mock.patch.object(adapter, "unused", adapter.unused if unused else None):
            return adapter.read(SessionRef(IDS["claude"], str(path)))

    def test_they_are_not_decoded_and_the_session_is_the_same(self):
        lines = [self.turn("p1", None, "user", "First."), *self.LOGS, self.turn("p2", "p1", "assistant", "Second."), *self.LOGS]
        expected = outcome(self.session(*lines, unused=False))
        self.assertEqual(expected[-1], ["First.", "Second."])
        with mock.patch.object(io_module, "loads", wraps=loads) as decode:
            self.assertEqual(outcome(self.session(*lines)), expected)
        self.assertEqual(decode.call_count, LEADING + 1)
        self.assertEqual(expected[1], hashlib.sha256(self.paths["claude"].read_bytes()).hexdigest())

    def test_a_link_of_the_parent_chain_is_kept_whatever_its_type(self):
        link = compact({"type": "file-history-snapshot", "uuid": "p2", "parentUuid": "p1", "sessionId": IDS["claude"]})
        attachment = compact({"parentUuid": "p2", "type": "attachment", "attachment": {"type": "x"}, "uuid": "p3"})
        progress = compact({"type": "progress", "parentUuid": "p3", "uuid": "p4"})
        session = self.session(self.turn("p1", None, "user", "First."), link, attachment, progress,
                               self.turn("p5", "p4", "assistant", "Second."))
        self.assertEqual([event.text for event in session.events], ["First.", "Second."])

    def test_leaving_them_out_moves_no_other_record_among_the_first(self):
        # Only the first records are searched for the mark of a version 1 import, which this conversation just quotes further on.
        marker = json.loads(self.turn("p1", None, "user", "[Imported from OpenAI Codex CLI session x]"))
        turns = [compact(dict(marker, isMeta=True)), self.turn("p2", "p1", "user", "First."), self.turn("p3", "p2", "assistant", "Second.")]
        for before in range(8):
            with self.subTest(before=before):
                session = self.session(*(self.LOGS * 2)[:before], *turns)
                self.assertEqual(outcome(session), outcome(self.session(*(self.LOGS * 2)[:before], *turns, unused=False)))
                self.assertEqual(session.provenance, {"legacy_import": True} if before < 5 else {})
        self.assertEqual(sum(found.key.startswith("claude") for found in self.engine().scan()), 1)

    def test_a_record_in_use_beside_one_is_kept_whatever_fields_it_has(self):
        # A transcript without uuids is read in the order of its records.
        def bare(kind, value, **fields):
            return compact(dict({"type": kind, "message": {"role": kind, "content": value}}, **fields))

        first, last = [bare("user", "First.")] * LEADING, bare("user", "Last.")
        command = "<command-name>/goal</command-name><command-args>Ship it</command-args>"
        for beside, expected in ((bare("assistant", "Second."), "Second."), (bare("user", "Second."), "Second."),
                                 (compact({"type": "system", "subtype": "local_command", "content": command}), "/goal Ship it"),
                                 (compact({"type": "attachment", "attachment": {"type": "queued_command", "prompt": "Queued.", "origin": {"kind": "human"}}}), "Queued.")):
            for glue in (b"", b"\0", b" ", b",", self.LOGS[0][:60]):
                with self.subTest(beside=beside, glue=glue):
                    session = self.session(*first, self.LOGS[-1] + glue + beside, last)
                    self.assertEqual([event.text for event in session.events], ["First."] * LEADING + [expected, "Last."])
                    self.assertEqual(outcome(session), outcome(self.session(*first, self.LOGS[-1] + glue + beside, last, unused=False)))

    def test_damage_to_them_is_reported_and_recovered_from_as_before(self):
        first, second, log = self.turn("p1", None, "user", "First."), self.turn("p2", "p1", "assistant", "Second."), self.LOGS[1]
        for damaged in ([first + log, second], [first, log + second], [first, log + log, second], [first, log + b"\0\0" + log, second],
                        [first, log[:90], second], [first, log[:90] + second], [first, log[:90] + log, second], [first, log + b"\0", second],
                        [first, log[:90], log, second], [first[:80], log, first, second], [first, log + second + log]):
            with self.subTest(damaged=damaged):
                for leading in ([], [self.LOGS[0]] * LEADING):  # among the first records, which are kept in any case, and after them
                    session = self.session(*leading, *damaged)
                    self.assertEqual(outcome(session), outcome(self.session(*leading, *damaged, unused=False)))
                    self.assertEqual([event.text for event in session.events], ["First.", "Second."])
                    self.assertEqual(len(session.issues), 1)

    def test_only_text_that_can_hold_a_surrogate_is_searched_for_one(self):
        for data in ('{"a": "\ud800"}', b'{"a": "\xed\xa0\x80"}', '{"a": "\\ud800"}', b'{"a": "\\ud800"}'):
            self.assertEqual(loads(data), {"a": "\ufffd"})
        with mock.patch.object(io_module, "LONE_SURROGATE") as search:
            self.session(self.turn("p1", None, "user", "漢字"))
            self.assertEqual(loads('{"a": "漢字"}'.encode("utf-8")), {"a": "漢字"})
        search.search.assert_not_called()


class LargerThanWhatIsKept(Workspace):
    """#154: what counts is the size of the records kept, not that of the file."""

    ID = THREAD

    def record(self, kind, **payload):
        return compact({"timestamp": "2026-10-15T11:00:00Z", "type": kind, "payload": payload})

    def message(self, role, text):
        kind = "input_text" if role == "user" else "output_text"
        return self.record("response_item", type="message", role=role, content=[{"type": kind, "text": text}])

    def noise(self, size=2000):
        """What fills a long rollout: nothing of it is part of the conversation."""
        blob = "{x}" * (size // 3)
        return [self.record("response_item", type="reasoning", summary=[], encrypted_content=blob),
                self.record("event_msg", type="token_count", info={"blob": blob}),
                self.record("event_msg", type="item_completed", thread_id="t", item={"type": "CommandExecution", "aggregated_output": blob}),
                self.record("event_msg", type="agent_message", message=blob),
                self.record("world_state", state=blob), self.record("compacted", replacement_history=[blob]),
                compact({"timestamp": "2026-10-15T11:00:00Z", "ordinal": 7, "type": "token_usage_record", "payload": {"blob": blob}})]

    def rollout(self, thread=THREAD, base=None, noise=(), extra=()):
        meta = dict({"id": thread, "cwd": str(self.project)}, **({"history_base": base} if base else {}))
        path = self.adapters["codex"].home / "sessions/2026/10/15" / ("rollout-2026-10-15T11-00-00-" + thread + ".jsonl")
        lines = [self.record("session_meta", **meta), *noise, self.message("user", "Ask " + thread[-1]), *noise,
                 self.record("event_msg", type="user_message", message="Ask " + thread[-1]), *noise,
                 self.message("assistant", "Answer " + thread[-1]), *extra]
        path.write_bytes(b"\n".join(lines) + b"\n")
        return path

    def kept(self, path, leading=LEADING):
        """Bytes of the records that are kept: the first ones in any case."""
        return sum(len(record) + 1 for number, record in enumerate(path.read_bytes().splitlines()) if number < leading or b"{x}" not in record)

    def read_codex(self, path, unused=True):
        adapter = self.adapters["codex"]
        with mock.patch.object(adapter, "unused", adapter.unused if unused else None):
            return adapter.read(SessionRef(IDS["codex"], str(path)))

    def limits(self, kept, size=2 << 30):
        for module in (io_module, adapters_module):
            for name, limit in (("MAX_TRANSCRIPT_BYTES", kept), ("MAX_FILE_BYTES", size)):
                patch = mock.patch.object(module, name, limit)
                patch.start()
                self.addCleanup(patch.stop)

    def test_a_rollout_larger_than_the_limit_is_read_without_what_nobody_uses(self):
        path = self.rollout(noise=self.noise())
        content = path.read_bytes()
        whole = outcome(self.read_codex(path, unused=False))
        self.assertEqual(whole[-1], ["Ask 1", "Answer 1"])
        self.limits(self.kept(path))
        self.assertGreater(len(content), 4 * self.kept(path))
        with mock.patch.object(io_module, "loads", wraps=loads) as decode:
            self.assertEqual(outcome(self.read_codex(path)), whole)
        self.assertEqual(decode.call_count, LEADING + 3)
        self.assertEqual(whole[1], hashlib.sha256(content).hexdigest())
        if zstd_available():
            session = self.read_codex(compress(path))
            self.assertEqual((session.revision, session.issues), (whole[0], []))

    def test_every_record_parse_uses_is_kept(self):
        typed = {"type": "UserMessage", "id": "i", "content": [{"type": "text", "text": "Undone."}]}
        extra = [self.record("event_msg", type="item_completed", thread_id="t", turn_id="u", item=typed),
                 self.message("user", "Undone."), self.record("event_msg", type="thread_rolled_back", num_turns=1),
                 self.record("response_item", type="function_call", name="f", call_id="1", arguments="{}"),
                 self.record("response_item", type="function_call_output", call_id="1", output="out"),
                 self.record("response_item", type="custom_tool_call", name="c", call_id="2", input="in"),
                 self.record("response_item", type="custom_tool_call_output", call_id="2", output="out"),
                 self.record("response_item", type="local_shell_call", call_id="3", action={"command": ["ls"]}),
                 self.record("response_item", type="web_search_call", action={"query": "q"})]
        path = self.rollout(noise=self.noise(), extra=extra)
        session = self.read_codex(path)
        self.assertEqual(outcome(session), outcome(self.read_codex(path, unused=False)))
        self.assertEqual([event.kind for event in session.events],
                         ["user", "assistant", "tool_call", "tool_result", "tool_call", "tool_result", "tool_call", "tool_call"])

    def test_a_record_in_use_beside_one_nobody_uses_is_kept_whatever_field_it_starts_with(self):
        answer = compact({"type": "response_item", "timestamp": "2026-10-15T11:00:00Z",
                          "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Beside"}]}})
        typed = compact({"type": "event_msg", "timestamp": "2026-10-15T11:00:00Z", "payload": {"type": "user_message", "message": "Beside"}})
        for noise in self.noise():
            for glue in (b"", b"\0", b" ", b",", noise[:60]):
                for beside in ([noise + glue + answer], [self.message("user", "Beside"), noise + glue + typed]):
                    with self.subTest(noise=noise[:90], glue=glue, beside=len(beside)):
                        path = self.rollout(noise=self.noise(), extra=beside)
                        session = self.read_codex(path)
                        self.assertEqual([event.text for event in session.events], ["Ask 1", "Answer 1", "Beside"])
                        self.assertEqual(outcome(session), outcome(self.read_codex(path, unused=False)))

    def test_a_rollout_without_a_session_meta_is_not_an_empty_one(self):
        path = self.rollout()
        path.write_bytes(b"\n".join(self.noise()) + b"\n")
        with self.assertRaisesRegex(SyncError, "lacks session_meta"):
            self.read_codex(path)

    def test_records_kept_and_file_size_each_have_a_limit_that_the_error_names(self):
        path = self.rollout(noise=self.noise())
        size = path.stat().st_size
        kept = self.kept(path)
        packed = Path(str(path) + ".zst")
        paths = [path] + ([packed] if zstd_available() else [])
        if len(paths) == 2:
            half = path.read_bytes().index(b"\n") + 1  # two frames: the first one declares only its own size
            packed.write_bytes(zstd_compress(path.read_bytes()[:half]) + zstd_compress(path.read_bytes()[half:]))
        for limits, named in (((kept, size), None), ((kept - 1, size), kept - 1), ((kept, size - 1), size - 1)):
            self.limits(*limits)
            for one in paths:
                with self.subTest(limits=limits, path=one.suffix):
                    if named is None:
                        self.assertEqual(len(self.read_codex(one).events), 2)
                        continue
                    with self.assertRaises(SyncError) as caught:
                        self.read_codex(one)
                    self.assertEqual(str(caught.exception), "transcript exceeds the {:g} MiB read limit: {}".format(named / (1 << 20), one))

    def test_a_reader_that_leaves_nothing_out_refuses_the_file_by_its_size(self):
        self.limits(1000)
        path = self.paths["muse"]
        self.assertGreater(path.stat().st_size, 1000)
        with mock.patch.object(io_module, "content_blocks", side_effect=AssertionError("read")), self.assertRaisesRegex(SyncError, "read limit"):
            self.read("muse")

    def test_memory_holds_the_records_and_not_the_file(self):
        path = self.rollout(noise=self.noise(300000) * 4)
        self.assertGreater(path.stat().st_size, 20 << 20)
        for one in [path] + ([Path(str(path) + ".zst")] if zstd_available() else []):
            with self.subTest(one.suffix):
                if one is not path:
                    one.write_bytes(zstd_compress(path.read_bytes()))
                self.assertLess(self.peak(lambda: self.assertEqual(len(self.read_codex(one).events), 2)), 8 << 20)

    def test_a_line_longer_than_the_limit_is_not_collected_first(self):
        path = self.rollout(extra=[self.record("world_state", state="x" * (20 << 20))])
        self.limits(1 << 20)
        with self.assertRaisesRegex(SyncError, "exceeds the 1 MiB read limit"):
            self.read_codex(path)
        self.assertLess(self.peak(lambda: self.assertRaises(SyncError, self.read_codex, path)), 8 << 20)

    def peak(self, action):
        action()  # imports
        tracemalloc.start()
        try:
            action()
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    def test_blocks_may_end_anywhere(self):
        path = self.base / "blocks.jsonl"
        damaged = b"\xef\xbb\xbf" + '{"a":"漢字\\n\u2028"}\r\n\n{"b":1}{"c":2}\n{"d":"cut\n{"e":3}\n{"f":"漢'.encode("utf-8")[:-1]
        for content in (damaged, b'{"a":1}', b"\n\n", b""):
            path.write_bytes(content)
            expected = read_records(path)
            for size in (1, 2, 3, 7):
                with self.subTest(content=content, size=size), mock.patch.object(io_module, "BLOCK", size):
                    self.assertEqual(read_records(path), expected)
        self.assertEqual(expected, ([], [], hashlib.sha256(b"").hexdigest()))
        path.write_bytes(b'{"a":1}\n\xef\xbb\xbf{"b":1}\n')  # a byte order mark is one only at the start
        self.assertEqual(read_records(path)[:2], ([{"a": 1}, {"b": 1}], ["torn record at line 2 dropped; its complete successor was kept"]))

    def while_reading(self, path, change):
        """Read path in small blocks, with change() run after the first."""
        blocks = io_module.plain_blocks

        def changing(stream):
            for number, block in enumerate(blocks(stream)):
                yield block
                if number == 0:
                    change()

        with mock.patch.object(io_module, "BLOCK", 64), mock.patch.object(io_module, "plain_blocks", changing):
            return read_records(path)

    def test_a_growing_file_is_read_up_to_its_size_at_open(self):
        path = self.base / "growing.jsonl"
        content = b"".join(line("user", number) + b"\n" for number in range(20))
        path.write_bytes(content)

        def append():
            with path.open("ab") as handle:
                handle.write(line("user", 20) + b"\n" + b'{"type":"half')

        records, issues, sha = self.while_reading(path, append)
        self.assertEqual(([record["n"] for record in records], issues, sha), (list(range(20)), [], hashlib.sha256(content).hexdigest()))

    def test_a_file_rewritten_while_it_is_read_is_reported_as_that(self):
        path = self.base / "rewritten.jsonl"
        content = b"".join(line("user", number) + b"\n" for number in range(20))
        # Malformed or ended where the reading goes on.
        for replacement in (b"@" * (len(content) - 1) + b"\n", b"@" * 100 + b"\n", b'{"other":1}\n'):
            path.write_bytes(content)

            def rewrite():
                path.write_bytes(replacement)
                os.utime(path, ns=(1, 1))  # whatever the clock's resolution

            with self.subTest(replacement=replacement[:9]), self.assertRaisesRegex(SyncError, "changed while reading; retry"):
                self.while_reading(path, rewrite)
        # Cut off while it was read, and longer again by the time it is checked.
        path.write_bytes(content)
        start = content[:content.index(b"\n") + 1]
        with mock.patch.object(io_module, "plain_blocks", lambda stream: (block for block in [start])), \
                self.assertRaisesRegex(SyncError, "changed while reading; retry"):
            read_records(path)

    def test_every_zstd_decoder_streams(self):
        path = compress(self.rollout(noise=self.noise(1 << 20)))
        expected = outcome(self.read_codex(path))
        self.assertEqual(expected[-1], ["Ask 1", "Answer 1"])
        with mock.patch.dict(sys.modules, {"compression": None, "compression.zstd": None, "zstandard": None}):
            if find_program("zstd") is None:
                self.skipTest("no zstd command")
            self.assertEqual(outcome(self.read_codex(path)), expected)
            path.write_bytes(path.read_bytes()[:-9])
            with self.assertRaisesRegex(SyncError, "cannot decompress"):
                self.read_codex(path)

    def test_inherited_history_counts_by_what_is_kept_too(self):
        noise = self.noise()
        first = self.rollout(noise=noise)
        second = self.rollout(FORK, position(first), noise)
        third = self.rollout(SECOND, position(second), noise)
        kept = [self.kept(first, 0), self.kept(second, 0), self.kept(third)]
        sizes = [path.stat().st_size for path in (first, second, third)]
        everything = ["Ask 1", "Answer 1", "Ask 3", "Answer 3", "Ask 4", "Answer 4"]
        for limits, texts, issues in (((sum(kept), sum(sizes[:2])), everything, []),
                                      ((sum(kept) - 1, sum(sizes)), everything[2:], [INHERITED_TOO_LARGE]),
                                      ((sum(kept), sum(sizes[:2]) - 1), everything[2:], [INHERITED_FILES_TOO_LARGE])):
            with self.subTest(limits=limits):
                self.limits(*limits)
                session = self.read_codex(third)
                self.assertEqual(([event.text for event in session.events], session.issues), (texts, issues))
        if zstd_available():
            self.limits(sum(kept), sum(sizes))
            compress(first)
            self.assertEqual([event.text for event in self.read_codex(third).events], everything)

    def opened(self, module):
        """The names of the transcripts whose content a module reads, as they are read."""
        names, blocks = [], io_module.content_blocks

        def spy(path, *args):
            names.append(Path(path).name)
            return blocks(path, *args)
        patch = mock.patch.object(module, "content_blocks", spy)
        patch.start()
        self.addCleanup(patch.stop)
        return names

    def test_a_transcript_that_is_too_large_is_read_once_and_not_on_every_pass(self):
        path = self.rollout(noise=self.noise())
        self.limits(self.kept(path) - 1)
        names = self.opened(io_module)

        def passed(run=lambda engine: engine.sync(days=None)):
            """(whether it was read, whether it was reported) by a process of its own."""
            engine, names[:] = self.engine(), []
            run(engine)
            engine.close()
            return path.name in names, [path.name in error and "read limit" in error for error in engine.errors] == [True]
        self.assertEqual(passed(), (True, True))
        self.assertEqual(passed(), (False, True))
        self.assertEqual(passed(lambda engine: engine.incoming("muse", str(self.project))), (False, True))
        with path.open("ab") as stream:
            stream.write(self.message("user", "More") + b"\n")
        self.assertEqual(passed(), (False, True))  # it only grew
        self.assertEqual(passed(lambda engine: engine.scan(days=None, force=True)), (True, True))
        self.adapters["codex"].options["workspace_map"] = {THREAD: str(self.project)}
        self.assertEqual(passed(), (True, True))  # another parse
        if zstd_available():
            path = compress(path)
            self.assertEqual([passed(), passed()], [(True, True), (False, True)])
            os.utime(str(path), (1, 1))
            self.assertEqual([passed(), passed()], [(True, True), (False, True)])
            path.unlink()
        path = self.rollout()  # another file in its place
        self.assertEqual(passed(), (True, False))
        engine = self.engine()
        self.assertEqual((engine.errors, engine.store.refusals()), ([], {}))
        self.rollout(noise=self.noise(), extra=[self.message("user", "x" * 9000)])
        engine.sync(days=None)
        self.assertEqual(len(engine.store.refusals()), 1)
        path.unlink()
        engine.sync(days=None)
        self.assertEqual(engine.store.refusals(), {})

    def test_a_transcript_that_was_read_since_it_was_too_large_is_read_again(self):
        path = self.rollout(noise=self.noise(), extra=[self.message("user", "x" * 9000)])
        size = path.stat().st_size
        self.limits(self.kept(path) - 1)
        engine = self.engine()

        def errors():
            engine.errors = []
            engine.sync(days=None)
            return len(engine.errors)
        self.assertEqual((errors(), len(engine.store.refusals())), (1, 1))
        with mock.patch.object(engine_module, "HOT_BYTES", 1):  # trimmed, and written to again: its parse is not kept
            with path.open("rb+") as stream:
                stream.truncate(position(path, "x" * 9000)["end_byte_offset"])
            self.assertEqual((errors(), engine.store.refusals()), (0, {}))
        with path.open("ab") as stream:
            while stream.tell() < size:
                stream.write(self.noise()[0] + b"\n")
        self.assertEqual(errors(), 0)

    def test_a_larger_file_in_the_place_of_one_that_was_too_large_is_read(self):
        path = self.rollout(noise=self.noise(), extra=[self.message("user", "x" * 9000)])
        self.limits(self.kept(path) - 1)
        engine = self.engine()
        engine.sync(days=None)
        self.assertEqual(len(engine.errors), 1)
        other = path.with_name("other")
        path.rename(other)  # its inode stays taken
        self.assertGreater(self.rollout(noise=self.noise(4000)).stat().st_size, other.stat().st_size)
        engine.errors = []
        engine.sync(days=None)
        self.assertEqual((engine.errors, engine.store.refusals()), ([], {}))

    def test_history_that_is_too_large_is_read_once_and_not_on_every_pass(self):
        noise = self.noise()
        first = self.rollout(noise=noise)
        second = self.rollout(FORK, position(first), noise)
        fits = self.kept(first, 0) + self.kept(second)
        names = self.opened(adapters_module)

        def passed():
            engine, names[:] = self.engine(), []
            session, = [s for s in engine.scan(days=None) if s.native_id == FORK]
            engine.close()
            return names, session.issues
        with mock.patch.object(engine_module, "HOT_BYTES", 1):  # still being written, so its parse is not kept
            self.limits(fits - 1)
            self.assertEqual(passed(), ([first.name], [INHERITED_TOO_LARGE]))
            self.assertEqual(passed(), ([], [INHERITED_TOO_LARGE]))
            self.limits(fits)
            self.assertEqual(passed(), ([first.name], []))


if __name__ == "__main__":
    unittest.main()
