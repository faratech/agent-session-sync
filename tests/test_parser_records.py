"""Record shapes the Claude, Muse, Antigravity and Copilot parsers must tell apart: what the
user said, what the harness wrote, and what a tool returned."""
import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import io
import json
import time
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
        # A prompt that quotes the record is kept whole.
        for quoted in (skill("\nWhy is this shown?"), skill("\n<command-args>now</command-args>\nWhy is this shown?")):
            self.assertEqual(self.events(self.claude(("user", quoted))), [("user", quoted)])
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
            "shell mode": (host, reply, ("user", "<bash-input>git status</bash-input>"),
                           ("user", "<bash-stdout>clean</bash-stdout><bash-stderr></bash-stderr>"), reply),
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
        failed = self.claude(shell[0], ("user", "<bash-stdout>1 failed</bash-stdout><bash-stderr></bash-stderr><bash-exit-code>2</bash-exit-code>"))
        self.assertEqual([(e.kind, e.text) for e in failed.events][1:], [("tool_result", "1 failed\nExit code 2")])
        # A prompt that quotes such output or commands is the user's.
        for quoted in ("<bash-stderr>boom</bash-stderr>\nWhy does this fail?",
                       "<bash-stdout>1 failed</bash-stdout> today, why was it <bash-stdout>0 failed</bash-stdout><bash-stderr></bash-stderr>",
                       "<bash-stdout>1 failed</bash-stdout><bash-stderr></bash-stderr>\n\nExplain this.",
                       "<bash-input>make</bash-input> works, why not <bash-input>make test</bash-input>"):
            self.assertEqual(self.events(self.claude(("user", quoted))), [("user", quoted)])
        # The last typed request keeps its place in a bounded context.
        session = self.claude(("user", "Fix the slow test."), *self.tool_steps(20), *shell)
        self.assertEqual([e.text for e in session.events if e.kind == "user"], ["Fix the slow test."])
        self.assertIn("user: Fix the slow test.", self.context(session))


    def test_a_long_prompt_that_starts_with_such_records_is_read_quickly(self):
        output = "<bash-stdout>a</bash-stdout><bash-stderr></bash-stderr>"
        skill = "<command-message>b</command-message>\n<command-name>/b</command-name>\n"
        started = time.process_time()
        for quoted in (output * 3000 + "Why?", output + "\n" * 100000 + "Why?", skill * 2000 + "Why?"):
            self.assertEqual([e.kind for e in self.claude(("user", quoted)).events], ["user"])
        self.assertLess(time.process_time() - started, 10)  # it took minutes

    def test_a_skill_record_can_name_its_format(self):
        record = "<command-message>pdf</command-message>\n<command-name>pdf</command-name>\n<skill-format>true</skill-format>"
        self.assertEqual(self.events(self.claude(("user", record))), [("user", "pdf")])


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


class MuseRecords(RecordCase):
    def journal(self, *payloads):
        """Records of one journal: runtime events, or accepted intents when they have an intent_id."""
        return [{"schema_version": 1, "id": "m%d" % index, "stream": {"kind": "session", "id": IDS["muse"]}, "sequence": index,
                 "recorded_at": 1792052385797831 + index, "payload": payload,
                 "payload_type": "runtime.user_intent.accepted" if "intent_id" in payload else "runtime.session"}
                for index, payload in enumerate(payloads, 1)]

    def run_event(self, run, kind, **fields):
        return {"event": dict(fields, kind=kind), "kind": "run", "run_id": run}

    def accepted(self, run, prompt):
        return {"intent_id": run, "model_messages": [{"content": [{"kind": "text", "text": prompt}]}]}

    def test_a_steer_prompt_that_opens_its_own_run_is_kept(self):
        # Issue #168: the run of a prompt typed mid-turn starts with an empty prompt.
        session = self.parse("muse", self.journal(
            self.accepted("run1", "Fix the login bug."), self.run_event("run1", "started", prompt="Fix the login bug."),
            self.run_event("run1", "assistant_message_committed", text="Fixed."),
            self.accepted("run2", "Add a test as well."), self.run_event("run2", "started", prompt=""),
            self.run_event("run2", "assistant_message_committed", text="Added.")))
        self.assertEqual(self.events(session), [
            ("user", "Fix the login bug."), ("assistant", "Fixed."), ("user", "Add a test as well."), ("assistant", "Added.")])

    def test_a_withdrawn_prompt_is_not_a_user_turn(self):
        # Issue #169: interrupted before any output, the prompt goes back to the composer.
        def prompt(run, value, *more):
            return (self.accepted(run, value), self.run_event(run, "user_prompt_display", prompt=value),
                    self.run_event(run, "started", prompt=value)) + more
        withdrawn = prompt("run1", "Fix the lgoin", self.run_event("run1", "run_retracted", reason="no_output_interrupt_restore"))
        session = self.parse("muse", self.journal(*withdrawn, *prompt(
            "run2", "Fix the login bug.", self.run_event("run2", "assistant_message_committed", text="Fixed."))))
        self.assertEqual(self.events(session), [("user", "Fix the login bug."), ("assistant", "Fixed.")])
        # A run retracted for a reason this parser does not know may have produced output.
        session = self.parse("muse", self.journal(*prompt("run1", "Fix it.", self.run_event("run1", "run_retracted", reason="other"))))
        self.assertEqual(self.events(session), [("user", "Fix it.")])
        # With nothing else in it, the session is not listed or handed off.
        self.write_records(self.paths["muse"], self.journal(*withdrawn))
        engine = self.engine()
        self.assertEqual([s.key for s in engine.scan(harness="muse", days=None)], [])
        self.assertEqual(engine.errors, [])

    def test_an_empty_tool_result_still_answers_its_call(self):
        # Issue #175
        session = self.parse("muse", self.journal(
            self.run_event("run1", "started", prompt="Create the file."),
            self.run_event("run1", "assistant_tool_calls_committed", tool_calls=[
                {"name": "shell", "call_id": "c1", "args": {"command": "touch a"}}, {"name": "shell", "call_id": "c2", "args": {"command": "ls"}}]),
            self.run_event("run1", "tool_result_batch_committed", results=[
                {"tool_call_id": "c1", "text": ""}, {"tool_call_id": "c2", "text": "a"}, {"tool_call_id": "c3", "text": None}])))
        self.assertEqual([(e.text, e.call_id, e.data) for e in session.events if e.kind == "tool_result"],
                         [("", "c1", {"output": ""}), ("a", "c2", {}), ("", "c3", {"output": ""})])


class CopilotRecords(RecordCase):
    def user(self, content, **data):
        return {"type": "user.message", "timestamp": "2026-10-15T10:00:00Z", "data": dict(data, content=content)}

    def test_messages_of_the_harness_are_not_user_turns(self):
        # Issue #170
        session = self.parse("copilot", [
            self.user("Fix the login bug."),
            self.user("Notification from a hook.", source="system"),
            self.user("Skill instructions.", source="skill-review"),
            self.user("\n<system_reminder>\nCustom instructions from web/AGENTS.md.\n</system_reminder>", source="instruction-discovery"),
            self.user("Please continue from where you left off.", source="thinking-exhausted-continuation"),
            self.user("Report of a subagent.", source="agent-1"),
            self.user("Keep going.", isAutopilotContinuation=True),
            self.user("", isAutopilotContinuation=True, transformedContent="Keep going."),
            self.user("Now add a test.", source="user"),
            self.user("/review", source="command-1"),
            self.user("Nightly check.", source="schedule-1"),
            self.user("On push.", source="automation-1"),
        ])
        self.assertEqual([e.text for e in session.events],
                         ["Fix the login bug.", "Now add a test.", "/review", "Nightly check.", "On push."])
        # A session another agent opened keeps that message: it is the only statement of the task.
        session = self.parse("copilot", [
            self.user("Review the parser.", source="agent-1"), self.user("Also the renderer.", source="agent-1")])
        self.assertEqual(self.events(session), [("user", "Review the parser.")])

    def test_a_resume_in_another_directory_moves_the_session(self):
        # Issue #171: a resume is recorded as session.resume, not as a second session.start.
        other = self.base / "other-project"
        other.mkdir()
        engine = self.engine()
        engine.scan(days=None)
        path, adapter = self.paths["copilot"], self.adapters["copilot"]
        size = path.stat().st_size
        self.append(path, {"type": "session.context_changed", "timestamp": "2026-10-15T11:00:00Z",
                           "data": {"cwd": str(other), "branch": "side"}})
        self.assertTrue(adapter.keeps_workspace(path, size))
        self.assertEqual(self.read("copilot").workspace, str(self.project))
        self.append(path, {"type": "session.resume", "timestamp": "2026-10-15T11:00:01Z",
                           "data": {"context": {"cwd": str(other), "branch": "dev"}}})
        self.assertFalse(adapter.keeps_workspace(path, size))
        session = self.read("copilot")
        self.assertEqual((session.workspace, session.branch), (str(other), "dev"))
        self.assertEqual([s.key for s in engine.scan(project=str(other), days=None)], [session.key])
        # A resume recorded without its context keeps what is known.
        self.append(path, {"type": "session.resume", "timestamp": "2026-10-15T11:00:02Z", "data": {}})
        session = self.read("copilot")
        self.assertEqual((session.workspace, session.branch), (str(other), "dev"))
        # Nor does one in the same directory without a branch, as when git could not be asked.
        self.append(path, {"type": "session.resume", "timestamp": "2026-10-15T11:00:03Z", "data": {"context": {"cwd": str(other)}}})
        self.assertEqual(self.read("copilot").branch, "dev")
        # A directory outside git has no branch, and not the one of the directory before it.
        self.append(path, {"type": "session.resume", "timestamp": "2026-10-15T11:00:04Z", "data": {"context": {"cwd": str(self.project)}}})
        session = self.read("copilot")
        self.assertEqual((session.workspace, session.branch), (str(self.project), ""))


if __name__ == "__main__":
    unittest.main()
