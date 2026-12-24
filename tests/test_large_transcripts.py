"""Joined and torn records on one line, records no parser uses, and transcripts over the memory limit."""
import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import hashlib
import json
import time
import unittest
from unittest import mock

from agent_session_sync import io as io_module
from agent_session_sync.adapters import SessionRef
from agent_session_sync.io import SyncError, loads, read_records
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

    def test_recovery_work_is_bounded(self):
        for piece in (b'{"type":"x","m":"cut', b'{"a":[' * 500, b'{"', b',{"a":' * 200 + b"1" + b"}" * 200, b'{"n":1}'):
            with self.subTest(piece=piece[:20]):
                started = time.monotonic()
                try:
                    self.read_line(b'{"type":"x",', piece * ((1 << 19) // len(piece)))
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
        self.assertEqual(decode.call_count, 2)
        self.assertEqual(expected[1], hashlib.sha256(self.paths["claude"].read_bytes()).hexdigest())

    def test_a_link_of_the_parent_chain_is_kept_whatever_its_type(self):
        link = compact({"type": "file-history-snapshot", "uuid": "p2", "parentUuid": "p1", "sessionId": IDS["claude"]})
        attachment = compact({"parentUuid": "p2", "type": "attachment", "attachment": {"type": "x"}, "uuid": "p3"})
        progress = compact({"type": "progress", "parentUuid": "p3", "uuid": "p4"})
        session = self.session(self.turn("p1", None, "user", "First."), link, attachment, progress,
                               self.turn("p5", "p4", "assistant", "Second."))
        self.assertEqual([event.text for event in session.events], ["First.", "Second."])

    def test_damage_to_them_is_reported_and_recovered_from_as_before(self):
        first, second, log = self.turn("p1", None, "user", "First."), self.turn("p2", "p1", "assistant", "Second."), self.LOGS[1]
        for damaged in ([first + log, second], [first, log + second], [first, log + log, second], [first, log + b"\0\0" + log, second],
                        [first, log[:90], second], [first, log[:90] + second], [first, log[:90] + log, second], [first, log + b"\0", second],
                        [first, log[:90], log, second], [first[:80], log, first, second], [first, log + second + log]):
            with self.subTest(damaged=damaged):
                session = self.session(*damaged)
                self.assertEqual(outcome(session), outcome(self.session(*damaged, unused=False)))
                self.assertEqual([event.text for event in session.events], ["First.", "Second."])
                self.assertEqual(len(session.issues), 1)

    def test_only_text_that_can_hold_a_surrogate_is_searched_for_one(self):
        for data in ('{"a": "\ud800"}', b'{"a": "\xed\xa0\x80"}', '{"a": "\\ud800"}', b'{"a": "\\ud800"}'):
            self.assertEqual(loads(data), {"a": "\ufffd"})
        with mock.patch.object(io_module, "LONE_SURROGATE") as search:
            self.session(self.turn("p1", None, "user", "漢字"))
            self.assertEqual(loads('{"a": "漢字"}'.encode("utf-8")), {"a": "漢字"})
        search.search.assert_not_called()


if __name__ == "__main__":
    unittest.main()
