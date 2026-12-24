"""Record shapes the Claude, Muse, Antigravity and Copilot parsers must tell apart: what the
user said, what the harness wrote, and what a tool returned."""
import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import io
import json
import unittest
from unittest import mock

from test_sync import IDS, Workspace, argparse_args
from agent_session_sync.adapters import HOST_STARTED, SessionRef
from agent_session_sync.cli import hook
from agent_session_sync.render import compact


class RecordCase(Workspace):
    def write_records(self, path, records):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        return path

    def parse(self, name, records):
        """The session `records` parse to, read from a file of their own."""
        return self.adapters[name].read(SessionRef(IDS[name], str(self.write_records(self.base / "records" / (IDS[name] + ".jsonl"), records))))

    def events(self, session):
        return [(e.kind, e.text) for e in session.events]


class ClaudeRecords(RecordCase):
    def chain(self, *records):
        """Claude records linked in order: (type, content or attachment, extra fields)."""
        result = []
        for index, (kind, content, *extra) in enumerate(records):
            record = {"uuid": "r%d" % index, "parentUuid": "r%d" % (index - 1) if index else None, "type": kind,
                      "cwd": str(self.project), "sessionId": IDS["claude"], "timestamp": "2026-10-15T10:00:%02dZ" % (index % 60)}
            if kind == "attachment":
                record["attachment"] = content
            else:
                record["message"] = {"role": kind, "content": content}
            result.append(dict(record, **(extra[0] if extra else {})))
        return result

    def claude(self, *records):
        return self.parse("claude", self.chain(*records))

    def queued(self, prompt, mode="prompt", **extra):
        return "attachment", dict({"type": "queued_command", "prompt": prompt, "commandMode": mode}, **extra)

    def test_a_queued_prompt_without_an_origin_is_a_user_event(self):
        # Issue #156: SDK hosts write no origin for a prompt typed mid-turn.
        session = self.claude(
            ("user", "Audit the parser."),
            self.queued("Check the renderer too."),
            self.queued("<task-notification>done</task-notification>", "task-notification"),
            self.queued("Reminder from the host.", origin={"kind": "unclassified"}),
            self.queued("Hidden reminder.", isMeta=True),
            self.queued("Hidden record.") + ({"isMeta": True},),
            ("assistant", "Checking both."),
        )
        self.assertEqual(self.events(session), [
            ("user", "Audit the parser."), ("user", "Check the renderer too."), ("assistant", "Checking both.")])

    def test_a_queued_prompt_with_an_image_keeps_its_text_and_the_attachment(self):
        # Issue #159: a prompt with pasted images is a list of blocks.
        image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aGVsbG8="}}
        session = self.claude(
            ("user", "Audit the parser."),
            self.queued([{"type": "text", "text": "The page looks like this."}, image], origin={"kind": "human"}),
            self.queued([image]),
            self.queued([{"type": "text", "text": "Not typed."}, image], origin={"kind": "unclassified"}),
            ("assistant", "I see it."),
        )
        self.assertEqual(self.events(session), [
            ("user", "Audit the parser."), ("user", "The page looks like this."), ("attachment", "image"),
            ("attachment", "image"), ("assistant", "I see it.")])
        self.assertEqual(session.events[2].data, image)

    def tool_steps(self, count):
        """Tool calls whose results fill a bounded context."""
        for index in range(count):
            yield "assistant", [{"type": "tool_use", "id": "t%d" % index, "name": "Bash", "input": {"command": "make"}}]
            yield "user", [{"type": "tool_result", "tool_use_id": "t%d" % index, "content": "x" * 3000}]

    def context(self, session):
        return compact(session, "transcript.md", "00000000-0000-4000-8000-000000000000")[0]

    def test_an_api_error_record_is_not_a_reply(self):
        # Issue #158: the CLI writes login and limit errors as assistant records.
        error = ("assistant", [{"type": "text", "text": "Please run /login"}], {"isApiErrorMessage": True})
        session = self.claude(("user", "Audit the parser."), ("assistant", "It is sound.", {"isApiErrorMessage": False}), error)
        self.assertEqual(self.events(session), [("user", "Audit the parser."), ("assistant", "It is sound.")])
        # The record still links the turns around it.
        session = self.claude(("user", "Audit the parser."), error, ("user", "Try again."), ("assistant", "It is sound."))
        self.assertEqual(self.events(session), [
            ("user", "Audit the parser."), ("user", "Try again."), ("assistant", "It is sound.")])

    def test_a_session_of_api_errors_alone_is_not_handed_off(self):
        # Issue #158
        self.write_records(self.paths["claude"], self.chain(
            ("user", "Host text.", {"isMeta": True}), ("assistant", "Please run /login", {"isApiErrorMessage": True})))
        engine = self.engine()
        engine.sync(days=None)
        self.assertEqual(engine.errors, [])
        self.assertIsNone(engine.store.previous(self.read("claude").key, "codex"))
        self.assertIsNotNone(engine.store.previous(self.read("muse").key, "codex"))

    def test_interruption_markers_are_not_user_turns(self):
        # Issue #160
        for marker in ("[Request interrupted by user]", "[Request interrupted by user for tool use]"):
            with self.subTest(marker=marker):
                session = self.claude(("user", "Fix the slow test."), *self.tool_steps(20),
                                      ("user", [{"type": "text", "text": marker}]))
                self.assertEqual([e.text for e in session.events if e.kind == "user"], ["Fix the slow test."])
                self.assertIn("user: Fix the slow test.", self.context(session))
                # A tool result beside the marker stays, and so does a message that quotes it.
                session = self.claude(
                    ("user", "Fix the slow test."),
                    ("assistant", [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]),
                    ("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "partial"}, {"type": "text", "text": marker}]),
                    ("user", "What does " + marker + " mean?"))
                self.assertEqual(self.events(session), [
                    ("user", "Fix the slow test."), ("tool_call", ""), ("tool_result", "partial"),
                    ("user", "What does " + marker + " mean?")])

    def test_skills_and_custom_commands_are_read_as_typed(self):
        # Issue #161: they are recorded with the message first and start a turn even without arguments.
        def skill(args):
            return "<command-message>fix-it</command-message>\n<command-name>/fix-it</command-name>" + args
        for args, typed in (("\n<command-args>the login bug</command-args>", "/fix-it the login bug"),
                            ("\n<command-args></command-args>", "/fix-it"), ("", "/fix-it")):
            with self.subTest(args=args):
                session = self.claude(
                    ("user", "<command-name>/clear</command-name>\n<command-message>clear</command-message>\n<command-args></command-args>"),
                    ("user", skill(args)), ("assistant", "Fixed."))
                self.assertEqual(self.events(session), [("user", typed), ("assistant", "Fixed.")])
                self.assertEqual(session.title, typed)
        # Markup without a name is kept as it is rather than dropped.
        unnamed = "<command-message>fix-it</command-message>"
        self.assertEqual(self.events(self.claude(("user", unnamed))), [("user", unnamed)])

    def test_a_session_only_a_host_program_prompted_is_marked(self):
        # Issue #157
        unclassified = {"isMeta": True, "origin": {"kind": "unclassified"}}
        reply = ("assistant", "Reviewed.")
        for extra in (dict(unclassified, turnOrigin="host_synthetic"), unclassified, {"isMeta": True, "turnOrigin": "host_synthetic"}):
            with self.subTest(extra=extra):
                session = self.claude(("user", "Review the diff.", extra), reply)
                self.assertEqual(self.events(session), [("assistant", "Reviewed.")])
                self.assertEqual(session.issues, [HOST_STARTED])
        host = ("user", "Review the diff.", unclassified)
        image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aGVsbG8="}}
        for name, records in {
            # Any prompt of the user's own, before or after the host's, makes it their conversation.
            "typed after": (host, reply, ("user", "Now fix it.")),
            "typed before": (("user", "Fix it."), reply, host, reply),
            "typed mid-turn": (host, self.queued("Fix it too."), reply),
            "image only": (host, reply, ("user", [image])),
            # Other hidden records say nothing about who started the session.
            "plain meta": (("user", "Caveat.", {"isMeta": True}), reply),
            "other origin": (("user", "Hello.", {"isMeta": True, "origin": {"kind": "peer"}, "turnOrigin": "peer"}), reply),
            "sidechain": (("assistant", "Hello."), host[:2] + (dict(unclassified, isSidechain=True),), reply),
        }.items():
            with self.subTest(name=name):
                self.assertEqual(self.claude(*records).issues, [])

    def test_shell_mode_records_are_tool_steps(self):
        # Issue #162: "!" commands and their output are not something the user said.
        shell = (("user", "<bash-input>git status</bash-input>"),
                 ("user", "<bash-stdout>clean</bash-stdout><bash-stderr>warning: old</bash-stderr>"))
        session = self.claude(*shell, ("assistant", "Nothing to commit."))
        self.assertEqual([(e.kind, e.text, e.name) for e in session.events], [
            ("tool_call", "", "Bash"), ("tool_result", "clean\nwarning: old", "Bash"), ("assistant", "Nothing to commit.", "")])
        self.assertEqual(session.events[0].data, {"arguments": {"command": "git status"}})
        # A command that printed nothing still has its result.
        silent = self.claude(shell[0], ("user", "<bash-stdout></bash-stdout><bash-stderr></bash-stderr>"))
        self.assertEqual([(e.kind, e.data) for e in silent.events][1:], [("tool_result", {"output": ""})])
        # The last typed request keeps its place in a bounded context.
        session = self.claude(("user", "Fix the slow test."), *self.tool_steps(20), *shell)
        self.assertEqual([e.text for e in session.events if e.kind == "user"], ["Fix the slow test."])
        self.assertIn("user: Fix the slow test.", self.context(session))


class AntigravityRecords(RecordCase):
    def step(self, index, kind, content, source="MODEL", status="DONE"):
        return {"step_index": index, "type": kind, "source": source, "status": status,
                "created_at": "2026-10-15T10:00:%02dZ" % index, "content": content}

    def test_subagent_conversations_are_not_sessions(self):
        # Issue #164
        child, brain = "aaaaaaaa-0000-4000-8000-000000000164", self.adapters["agy"].home / "brain"
        marker = brain / IDS["agy"] / ".system_generated/subagents" / (child + ".json")
        marker.parent.mkdir()
        marker.write_text(json.dumps({"conversationId": child, "spawnStepIndex": 1}), encoding="utf-8")
        transcript = self.write_records(brain / child / ".system_generated/logs/transcript_full.jsonl", [
            self.step(0, "SYSTEM_MESSAGE", "Review the parser.", "SYSTEM"), self.step(1, "PLANNER_RESPONSE", "Reviewed.")])
        self.assertEqual([ref.native_id for ref in self.adapters["agy"].discover()], [IDS["agy"]])
        engine = self.engine()
        engine.sync(days=None)
        self.assertEqual(engine.errors, [])
        self.assertIsNone(engine.store.previous("agy:default:" + child, "codex"))
        # Its hooks record no workspace, inject nothing and request no sync.
        for sid, event in ((child, "start"), (child, "stop"), (IDS["agy"], "stop")):
            with self.subTest(sid=sid, event=event):
                payload = {"conversationId": sid, "workspacePaths": [str(self.project)], "transcriptPath": str(transcript)}
                with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), mock.patch.object(engine, "sync") as sync:
                    self.assertEqual(hook(engine, argparse_args(harness="agy", event=event)), {})
                self.assertEqual(sync.called, sid != child)
                self.assertEqual(bool(engine.store.workspace("agy", sid)), sid != child)

    def message(self, body):
        return "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n<SYSTEM_MESSAGE>\n" + body + "\n</SYSTEM_MESSAGE>"

    def test_results_of_background_commands_are_kept(self):
        # Issue #166
        finished = ("[Message] timestamp=2026-10-15T10:00:04Z sender=task-7 priority=MESSAGE_PRIORITY_HIGH "
                    "content=Task id \"task-7\" finished with result:\n\nThe command exited with code 1.\nOutput: 2 failed </SYSTEM_MESSAGE>")
        session = self.parse("agy", [
            self.step(0, "USER_INPUT", "<USER_REQUEST>Run the suite.</USER_REQUEST>", "USER_EXPLICIT"),
            self.step(1, "PLANNER_RESPONSE", "Half a rep", status="RUNNING"),
            self.step(2, "GENERIC", "Tool is running as a background task: task-7\n10 passed", status="RUNNING"),
            self.step(3, "SYSTEM_MESSAGE", self.message("Stop hook: continue, whoever the sender=is."), "SYSTEM"),
            self.step(4, "SYSTEM_MESSAGE", self.message(finished), "SYSTEM"),
            self.step(5, "GENERIC", "Stopped.", status="CANCELED"),
            self.step(6, "SYSTEM_MESSAGE", "An unknown form from sender=task-8", "SYSTEM"),
            self.step(7, "PLANNER_RESPONSE", "Two tests fail."),
        ])
        self.assertEqual(self.events(session), [
            ("user", "Run the suite."), ("tool_result", "Tool is running as a background task: task-7\n10 passed"),
            ("tool_result", "Task id \"task-7\" finished with result:\n\nThe command exited with code 1.\nOutput: 2 failed </SYSTEM_MESSAGE>"),
            ("tool_result", "Stopped."), ("assistant", "Two tests fail.")])


if __name__ == "__main__":
    unittest.main()
