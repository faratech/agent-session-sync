"""Harness-specific readers behind a shared, versioned adapter contract."""
import json
import os
import re
import subprocess
import tempfile
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .discovery import Installation
from .io import (LEADING, MAX_FILE_BYTES, MAX_TRANSCRIPT_BYTES, Room, SyncError, TranscriptTooLarge, appended_matches,
                 content_blocks, digest, json_bytes, loads, nobody_uses, read_records, split_lines, whole, workspace_path,
                 zstd_available, zstd_first_line)
from .model import Event, Session, MARKER, identity, timestamp

WORKSPACE_UNKNOWN = "workspace unknown; supply workspace_map or capture a hook notification"
# Marks a Claude session a host program started and no user has prompted yet.
HOST_STARTED = "started by a host program without a user prompt"
# Bump when a built-in parser's output changes so cached parses are refreshed.
PARSER_VERSION = 6


@dataclass
class SessionRef:
    native_id: str
    path: str

    def __post_init__(self):
        if not isinstance(self.native_id, str) or not self.native_id or not isinstance(self.path, str) or not self.path:
            raise SyncError("session references require nonempty native_id and path strings")


def text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(part for part in (text(item) for item in value if isinstance(item, (str, dict))) if part)
    if isinstance(value, dict):
        if value.get("type", value.get("kind")) in ("text", "input_text", "output_text"):
            return value.get("text") or ""
        return text(value.get("content", ""))
    return ""


# A part never runs past its own closing tag: a prompt that quotes several records would match, and slowly.
SKILL_RECORD = re.compile(r"<command-message>(?:(?!</command-message>).)*</command-message>\s*"
                          r"<command-name>(?:(?!</command-name>).)*</command-name>\s*(?:<skill-format>true</skill-format>\s*)?"
                          r"(?:<command-args>.*</command-args>\s*)?", re.S)
# What "!" shell mode records, and nothing else: a prompt can quote it.
SHELL_INPUT = re.compile(r"<bash-input>((?:(?!</bash-input>).)*)</bash-input>", re.S)
SHELL_OUTPUT = re.compile(r"(?=<bash-)(?:<bash-stdout>((?:(?!</bash-stdout>).)*)</bash-stdout>\s*)?"
                          r"(?:<bash-stderr>((?:(?!</bash-stderr>).)*)</bash-stderr>\s*)?"
                          r"(?:<bash-exit-code>(\d+)</bash-exit-code>\s*)?", re.S)


def slash_command(value):
    """'/name args' for a recorded slash command whose arguments are the user's own words.

    Claude records a skill or custom command message-first. It starts a turn, so without
    arguments its name is the request; a built-in (name first, like /clear) gives "" then.
    """
    if value.startswith("<command-message>") and not SKILL_RECORD.fullmatch(value):
        return ""  # a prompt that quotes such a record
    args = re.search(r"<command-args>(.*?)</command-args>", value, re.S)
    name = re.search(r"<command-name>(.*?)</command-name>", value, re.S)
    words = args.group(1).strip() if args else ""
    if name and (words or value.startswith("<command-message>")):
        return (name.group(1).strip() + " " + words).strip()
    return ""


def choose_title(prompts, fallback):
    """The first prompt that states a task; a slash command with at most one
    argument (/effort medium) names a setting, while /goal <objective> is a task."""
    prompts = [t for t in prompts if t.strip()]
    title = next((t for t in prompts if not re.fullmatch(r"/\S+(\s+\S+)?", t.strip())), prompts[0] if prompts else fallback)
    return title[:100].replace("\n", " ")


class Adapter:
    """Plugins implement discover/read/launch. Native rendering is optional."""
    native_import = False
    format_name = "unknown"
    # The JSONL records parse() never uses, which are left out while reading: (how their lines start,
    # what every record it does use holds), two patterns over bytes. None: nothing is left out.
    unused = None

    def __init__(self, installation, options=None):
        self.installation = installation
        self.options = options or {}
        self.home = Path(installation.home)

    @property
    def endpoint(self):
        return self.installation.endpoint

    def discover(self):
        raise NotImplementedError

    def keeps_workspace(self, path, size):
        """Whether records appended to the transcript at path after its first `size` bytes leave
        the workspace parsed from those bytes unchanged, so a scan scoped to another project may
        skip the grown file unread. Only append-only transcripts whose head settles the
        workspace say yes; by default the file is read again."""
        return False

    def load(self, ref):
        """(records, issues, digest of the file) of one session, for an adapter that has to add
        records kept outside its transcript."""
        return read_records(ref.path, self.unused)

    def read(self, ref):
        records, issues, source_sha = self.load(ref)
        try:
            session = self.parse(records, ref)
        except (AttributeError, TypeError, RecursionError) as exc:
            # A field of the wrong JSON type (a string where an object belongs) is a malformed transcript.
            raise SyncError("malformed {} transcript {}: {}".format(self.installation.harness, ref.path, exc))
        session.source_sha = source_sha
        session.source_path = str(Path(ref.path).absolute())
        session.issues.extend(issues)
        if session.title == session.native_id and not getattr(session, "titled", False):
            session.title = choose_title([e.text for e in session.events if e.kind == "user"], session.native_id)
        for record in records:
            if isinstance(record.get("agent_session_sync"), dict):
                session.provenance = record["agent_session_sync"]
                break
        # Context prompts identify their transfer, including when recorded by another harness.
        if not session.provenance:
            for event in session.events:
                match = re.search(re.escape(MARKER) + r"([a-f0-9-]{36})\]", event.text)
                if match:
                    session.provenance = {"transfer_id": match.group(1), "context": True}
                    break
        if getattr(session, "user_title", False):
            # Kept with the parse (cached), so a continuation's merge keeps the user's title.
            session.provenance = dict(session.provenance, user_title=True)
        session.validate()
        return session

    def session(self, ref, workspace="", **kwargs):
        return Session(self.installation.harness, ref.native_id, workspace, [],
                       profile=self.installation.profile, **kwargs)

    def add(self, session, record, kind, value="", name="", call_id="", data=None):
        if not value and not data and kind != "attachment":
            return
        event_id = str(record.get("uuid") or record.get("id") or record.get("sequence") or record.get("step_index") or len(session.events))
        session.events.append(Event(identity(session.key, event_id, str(len(session.events))), kind, value,
                                    timestamp(record.get("timestamp") or record.get("recorded_at") or record.get("created_at")),
                                    str(name or ""), str(call_id or ""), data or {}))

    def launch(self, context_path):
        prompt = "Read {} and continue the task described there. {}{}]".format(
            context_path, MARKER, Path(context_path).parent.name)
        exe = self.installation.executable or self.installation.harness
        name = self.installation.harness
        if name == "agy":
            return [exe, "--prompt-interactive", prompt]
        if name == "copilot":
            return [exe, "-i", prompt]
        return [exe, prompt]

    def resume(self, session_id):
        exe = self.installation.executable or self.installation.harness
        return {"codex": [exe, "resume", session_id], "claude": [exe, "--resume", session_id],
                "muse": [exe, "resume", session_id], "agy": [exe, "--conversation", session_id],
                "copilot": [exe, "--resume", session_id]}[self.installation.harness]


# rollout-<time>-<thread id>.jsonl, where the thread id is also the rollout id. A thread reverted to an
# earlier prompt continues in rollout-<time>-<thread id>_<rollout id>.jsonl. The time is missing from
# a renamed copy, which is still matched by its last id.
ROLLOUT_NAME = re.compile(r"(?:^rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-)?([a-f0-9-]{36})(?:_([a-f0-9-]{36}))?\.jsonl(?:\.zst)?$")
# Session issue: a rollout this one continues is missing or could not be read. It can come back
# (restored, unarchived, a zstd decoder installed) while the transcript itself stays unchanged, so
# Engine.scan stamps a parse with this issue with the state of that rollout's files too.
INHERITED_UNAVAILABLE = "inherited history unavailable; earlier turns are missing"
# Session issue: the history is known to be over the read limit. This does not change; it can be cached.
INHERITED_TOO_LARGE, INHERITED_FILES_TOO_LARGE = (
    "inherited history exceeds the {:g} MiB read limit; earlier turns are missing".format(limit / (1 << 20))
    for limit in (MAX_TRANSCRIPT_BYTES, MAX_FILE_BYTES))
MAX_ANCESTORS = 256


def without_media_labels(content):
    """A Codex user message's content without the text blocks Codex writes around attached media:
    '<image name=[Image #1] path="...">' before a local image and '</image>' after it, and the
    same for audio. Such text with no media beside it is the user's own."""
    if not isinstance(content, list):
        return content
    media = [{"input_image": "image", "input_audio": "audio"}.get(block.get("type")) if isinstance(block, dict) else None
             for block in content]
    kept = []
    for block, before, after in zip(content, [None] + media, media[1:] + [None]):
        label = block.get("text") if isinstance(block, dict) and block.get("type") == "input_text" else None
        if isinstance(label, str) and (
                after and (label == "<" + after + ">" or label.startswith("<" + after + " name=") and label.endswith(">"))
                or before and label == "</" + before + ">"):
            continue
        kept.append(block)
    return kept


def typed_among(content, prompt):
    """Whether prompt is what a message's text blocks say once some of them (notes) are left out.
    The older user_message records join the texts without a line break."""
    rest = {prompt}
    for value in map(text, content if isinstance(content, list) else ()):
        if value in rest:
            return True
        if value:
            rest |= {r[len(value) + skip:] for r in rest for skip in (0, 1) if r.startswith(value + "\n" * skip)}
    return False


class Codex(Adapter):
    native_import = True
    format_name = "rollout JSONL (session_meta / response_item)"
    # Encrypted reasoning, token counts, the world state, a compaction's copy of the history and the
    # events that repeat a response item: most of a long rollout. Whatever parse() reads is excepted here.
    unused = (re.compile(
        rb'\{"timestamp":"[^"\\]*",(?:"ordinal":\d+,)?"type":"(?:'
        rb'(?!(?:session_meta|response_item|event_msg)")'
        rb'|response_item","payload":\{"type":"(?!(?:message|function_call|custom_tool_call|local_shell_call|web_search_call'
        rb'|function_call_output|custom_tool_call_output)")'
        rb'|event_msg","payload":\{"type":"(?!(?:user_message|item_completed|thread_rolled_back)")'
        rb'|event_msg","payload":\{"type":"item_completed",(?:"\w+":"[^"\\]*",)*"item":\{"type":"(?!UserMessage")'
        rb')'), re.compile(rb'"type"\s*:\s*"(?:session_meta|response_item|event_msg)"'))

    def __init__(self, installation, options=None):
        super().__init__(installation, options)
        # {rollout: [offset, room]}: its records up to there did not fit into that much. Finding that
        # out takes as long as reading them; Engine.scan keeps it from one scan to the next.
        self.refused_bases = {}

    def keeps_workspace(self, path, size):
        return not str(path).endswith(".zst")  # the first session_meta names the workspace

    def read(self, ref):
        quick = self.subagent(ref)
        if quick is not None:
            return quick
        try:
            return super().read(ref)
        except FileNotFoundError:
            # Codex compressed the rollout between discovery and this read.
            if ref.path.endswith(".zst") or not Path(ref.path + ".zst").is_file():
                raise
            return super().read(SessionRef(ref.native_id, ref.path + ".zst"))

    def rollouts(self, folder):
        """(thread id, rollout id, path) of a folder's rollouts, plain files first."""
        for pattern in ("**/rollout-*.jsonl", "**/rollout-*.jsonl.zst"):
            for path in sorted((self.home / folder).glob(pattern)):
                match = ROLLOUT_NAME.search(path.name)
                if match:
                    yield match.group(1), match.group(2) or match.group(1), str(path)

    def copies(self):
        """Rollout id: the places it may be read from, as paths of its plain file."""
        found = {}
        for folder in ("sessions", "archived_sessions"):
            for _, rollout, path in self.rollouts(folder):
                found.setdefault(rollout, []).append(path[:-4] if path.endswith(".zst") else path)
        return found

    @staticmethod
    def copies_state(paths):
        """What decides whether a rollout can be read: its files and whether there is a zstd decoder.
        A failure that leaves no trace in them (no memory to decode one) is tried again once a day."""
        found = [zstd_available()]
        for path in sorted({p for plain in paths for p in (plain, plain + ".zst")}):
            try:
                stat = os.stat(path)
                # Becoming readable again changes neither its size nor its time of modification.
                found.append([path, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, os.access(path, os.R_OK)])
            except OSError:
                continue
        return digest(json_bytes(found + [int(time.time() // 86400)] if len(found) > 1 else found))

    def discover(self):
        rollouts, plain, newest = list(self.rollouts("sessions")), set(), {}
        for thread, rollout, path in rollouts:
            if not path.endswith(".zst"):
                plain.add(rollout)
            # A revert keeps the thread's old rollout, which the new one continues (see load); only the
            # newest is the thread. Each revert's rollout id starts with its time. The time in the file
            # name does not order them: Codex writes local time there, our imports have UTC.
            newest[thread] = max(newest.get(thread, (False, "")), (rollout != thread, rollout))
        # Codex compresses cold rollouts and removes the plain file. Without a zstd decoder they are
        # skipped, as before compressed rollouts were read, instead of failing every sync.
        readable = zstd_available()
        for thread, rollout, path in rollouts:
            if rollout == newest[thread][1] and (not path.endswith(".zst") or readable and rollout not in plain):
                yield SessionRef(thread, path)

    def load(self, ref):
        """The rollout's records, preceded by those of the rollouts it continues.

        A forked thread, or one reverted to an earlier prompt, starts a rollout that holds only
        its own records. history_base in its session_meta names the rollout before it.
        """
        room = Room()
        records, issues, source_sha = read_records(ref.path, self.unused, room)
        head = next((r for r in records if r.get("type") == "session_meta"), {})
        meta = head.get("payload")
        if not isinstance(meta, dict) or meta.get("history_base") is None or self.is_subagent(meta):
            return records, issues, source_sha
        rest = [r for r in records if r is not head]
        name = ROLLOUT_NAME.search(Path(ref.path).name)
        inherited, provenance, missing, found = self.inherited(
            meta["history_base"], (name.group(2) or name.group(1)) if name else meta.get("id"), Room(MAX_TRANSCRIPT_BYTES - room.kept))
        if missing and not provenance and self.is_v1_import(meta):
            provenance = {"legacy_import": True, "target": ""}  # it copied the instructions of the import that is gone
        if provenance and not head.get("agent_session_sync") and (not provenance.get("legacy_import") or self.prompts(rest)):
            # A fork or revert of an import is still that import, continued. One of a v1 import says so
            # only with prompts of its own: its source and its parent hold the rest.
            head = dict(head, agent_session_sync=provenance)
        if missing:
            head = dict(head, missing_rollout=missing)
        return [head] + inherited + rest, issues + found, source_sha

    def inherited_size(self, path, copies=None):
        """Decoded bytes of the rollouts the one at path continues, from their first records alone.
        copies: called for self.copies(), which walks every folder, once it is needed."""
        total, seen, meta = 0, set(), self.first_meta(path)
        if meta and self.is_subagent(meta):
            return 0  # only its first record is read
        while meta and isinstance(meta.get("history_base"), dict) and len(seen) <= MAX_ANCESTORS:
            rollout, end = meta["history_base"].get("thread_id"), meta["history_base"].get("end_byte_offset")
            if not isinstance(rollout, str) or rollout in seen or type(end) is not int or end <= 0:
                break
            seen.add(rollout)
            metas = (self.first_meta(p) for plain in (copies or self.copies)().get(rollout, []) for p in (plain, plain + ".zst"))
            meta = next((m for m in metas if m), None)
            total += end if meta else 0
        return total

    def inherited(self, base, own, room):
        """(records, import provenance, unreadable rollout or "", issues) of the rollouts that rollout
        `own` continues, oldest first: as many of the latest as there is room for.

        base names an earlier rollout by rollout id and the offset just after the last record taken
        from it, in decoded bytes. That rollout can itself continue another one. Those that can
        be read are kept: they directly precede this rollout's own turns.
        """
        segments, provenance, missing, issues, seen, rollout, size = [], None, "", [], {own}, "", 0
        try:
            paths = self.copies()
            while base is not None:
                rollout, end = base["thread_id"], base["end_byte_offset"]
                if rollout in seen or len(seen) > MAX_ANCESTORS or type(end) is not int or end <= 0:
                    raise SyncError("invalid history_base")
                size += end
                if size > MAX_FILE_BYTES:
                    issues.append(INHERITED_FILES_TOO_LARGE)
                    break
                seen.add(rollout)
                left, known = room.limit - room.kept, self.refused_bases.get(rollout)
                if known and end >= known[0] and left <= known[1]:
                    raise TranscriptTooLarge("known to be too large")
                try:
                    records, path = self.read_prefix(paths.get(rollout, []), end, issues, room)
                except TranscriptTooLarge:
                    self.refused_bases[rollout] = [end, left]
                    raise
                head = next(r for r in records if r.get("type") == "session_meta")
                segments.append([r for r in records if r.get("type") != "session_meta"])
                provenance = head.get("agent_session_sync") or provenance
                base = head["payload"].get("history_base")
                if base is None and not provenance and self.is_v1_import(head["payload"]):
                    provenance = {"legacy_import": True, "target": path}  # the registry knows it by this path
        except TranscriptTooLarge:
            issues.append(INHERITED_TOO_LARGE)
        except (SyncError, OSError, KeyError, TypeError, AttributeError, StopIteration):
            issues.append(INHERITED_UNAVAILABLE)
            missing = str(rollout) or "unknown"
        return [r for segment in reversed(segments) for r in segment], provenance, missing, list(dict.fromkeys(issues))

    def read_prefix(self, paths, size, issues, room):
        """The records in the first size decoded bytes of a rollout, from the first copy that has them,
        and the path of its plain file."""
        for plain, path in ((plain, p) for plain in paths for p in (plain, plain + ".zst")):
            if path.endswith(".zst") and not zstd_available():
                continue
            records, damaged, taken, left = [], False, 0, Room(room.limit - room.kept)
            try:
                with open(path, "rb", buffering=0) as stream, closing(content_blocks(path, stream, size)) as blocks:
                    for line, last in split_lines(blocks, path, left.limit):
                        taken += len(line) + (not last)
                        skip = nobody_uses(line, self.unused)
                        if last or skip and whole(line):
                            continue
                        if not skip:
                            left.add(len(line) + 1, path)
                        try:
                            record = loads(line)
                        except ValueError:
                            record = None
                        if isinstance(record, dict):
                            records += [] if skip else [record]
                        elif line.strip():
                            damaged = True
            except TranscriptTooLarge:
                raise
            except (OSError, SyncError):
                continue
            if taken < size or line:
                continue  # not the file this position was taken from
            if damaged:
                issues.append("damaged record in inherited history dropped")  # Codex skips it too
            room.kept += left.kept
            return records, plain
        raise SyncError("no readable copy")

    @staticmethod
    def is_subagent(meta):
        return meta.get("thread_source") == "subagent" or isinstance(meta.get("source"), dict) and "subagent" in meta["source"]

    @staticmethod
    def is_v1_import(meta):
        return (meta.get("base_instructions") or {}).get("text", "").startswith("External import of Claude Code session")

    @staticmethod
    def first_record(path):
        """A rollout's first record, reading little beyond it; None when it cannot be read."""
        try:
            if path.endswith(".zst"):
                line = zstd_first_line(path, 4 << 20)
            else:
                with open(path, "rb") as handle:
                    line = handle.readline(4 << 20)
            return loads(line) if line.endswith(b"\n") else None
        except (OSError, ValueError, SyncError):
            return None

    def first_meta(self, path):
        record = self.first_record(path)
        meta = record.get("payload") if isinstance(record, dict) and record.get("type") == "session_meta" else None
        return meta if isinstance(meta, dict) else None

    def subagent(self, ref):
        """A subagent rollout parses to its session_meta alone, so only that first record is
        read: a large one still being written is otherwise read in full on every sync, and
        a compressed one is decoded in full. None: not a subagent, or the full read decides."""
        record = self.first_record(ref.path)
        meta = record.get("payload") if isinstance(record, dict) and record.get("type") == "session_meta" else None
        if not isinstance(meta, dict) or not self.is_subagent(meta):
            return None
        try:
            session = self.parse([record], ref)
        except (AttributeError, TypeError, SyncError):
            return None
        session.source_path = str(Path(ref.path).absolute())
        return session

    @staticmethod
    def prompts(records):
        """(typed text, whether an image or audio clip was attached) of each prompt."""
        prompts = []
        for record in records:
            payload = (record.get("payload") or {}) if record.get("type") == "event_msg" else {}
            item = payload.get("item")
            if payload.get("type") == "user_message":
                prompts.append((payload.get("message", ""), any(payload.get(k) for k in ("images", "audio", "local_images", "local_audio"))))
            elif payload.get("type") == "item_completed" and isinstance(item, dict) and item.get("type") == "UserMessage":
                # Newer builds record typed prompts as completed UserMessage items instead.
                parts = item.get("content")
                prompts.append((text(parts), isinstance(parts, list) and any(
                    isinstance(part, dict) and part.get("type") in ("image", "audio", "local_image", "local_audio") for part in parts)))
        return prompts

    def parse(self, records, ref):
        if not records:
            # A rollout is created before its first record; it holds no session yet.
            return self.session(ref)
        meta = next((r.get("payload", {}) for r in records if r.get("type") == "session_meta"), None)
        if meta is None:
            raise SyncError("Codex transcript lacks session_meta: " + ref.path)
        session = self.session(ref, meta.get("cwd", ""), branch=(meta.get("git") or {}).get("branch", ""))
        if isinstance(meta.get("id"), str) and meta["id"].strip():
            # The rollout names its own session; a renamed or copied file is still that session.
            if session.title == session.native_id:
                session.title = meta["id"]
            session.native_id = meta["id"]
        if self.is_v1_import(meta):
            session.provenance = {"legacy_import": True}
        session.missing_rollout = next((r["missing_rollout"] for r in records if r.get("missing_rollout")), "")  # transient, see load
        if self.is_subagent(meta):
            return session
        prompts = self.prompts(records)
        turns = []  # where each typed prompt's events start
        for record in records:
            payload = record.get("payload") or {}
            if record.get("type") == "event_msg" and payload.get("type") == "thread_rolled_back":
                # The user undid the last turns; Codex drops them, back to the first prompt at most.
                count = payload.get("num_turns")
                if turns and type(count) is int and count > 0:
                    del session.events[turns[-min(count, len(turns))]:]
                    del turns[-count:]
            if record.get("type") != "response_item":
                continue
            kind = payload.get("type")
            if kind == "message":
                role = payload.get("role")
                content = without_media_labels(payload.get("content")) if role == "user" else payload.get("content")
                value = text(content)
                if role == "user":
                    # The older user_message records join the texts of one prompt without a line break.
                    joined = "".join(map(text, content)) if isinstance(content, list) else value
                    # A file Codex could not attach leaves a note about it before, between or after the typed text.
                    prompt = next((p for p in prompts if p[0] in (value, joined)), None) or next(
                        (p for p in prompts if p[1] and p[0] and (value.endswith("\n" + p[0]) or value.startswith(p[0] + "\n")
                                                                  or typed_among(payload.get("content"), p[0]))), None)
                    if prompt is None:
                        continue
                    prompts.remove(prompt)
                    value = value if prompt[0] == joined else prompt[0]
                    turns.append(len(session.events))
                if role in ("user", "assistant"):
                    self.add(session, record, role, value)
                    for block in payload.get("content", []):
                        if isinstance(block, dict) and block.get("type") in ("input_image", "image"):
                            self.add(session, record, "attachment", "image", data={"reference": block.get("image_url", "")})
                        elif isinstance(block, dict) and block.get("type") == "input_audio":
                            # Archives store inline images once (blobs.py) but not audio, so inline audio is left out.
                            self.add(session, record, "attachment", "audio", data={"reference": block.get("file_id", "")})
            elif kind in ("function_call", "custom_tool_call", "local_shell_call", "web_search_call"):
                self.add(session, record, "tool_call", name=payload.get("name", kind), call_id=payload.get("call_id"),
                         data={"arguments": payload.get("arguments", payload.get("input", payload.get("action", {})))})
            elif kind in ("function_call_output", "custom_tool_call_output"):
                value = payload.get("output", "")
                self.add(session, record, "tool_result", value if isinstance(value, str) else text(value),
                         call_id=payload.get("call_id"), data={"output": value})
        return session


NEW_ROOT = re.compile(rb'"parentUuid"\s*:\s*null')
# Claude Code's own user records for a turn the user stopped.
INTERRUPTED = ("[Request interrupted by user]", "[Request interrupted by user for tool use]")
SESSION_START = re.compile(rb'"session\.(?:start|resume)"')


class Claude(Adapter):
    native_import = True
    format_name = "project JSONL (user / assistant)"
    # Request logs and other bookkeeping. Types whose records have a uuid (attachments, progress) are not
    # among them: the parent chain leads through those. A message without a uuid is still used by its type.
    unused = (re.compile(rb'\{"type":"(?:api-request(?:-blob|-shape)?|call-started|data-flow-records|file-history-snapshot|queue-operation)",'),
              re.compile(rb'"(?:(?:uuid|parentUuid|cwd|gitBranch|customTitle|aiTitle|agent_session_sync)"\s*:'
                         rb'|type"\s*:\s*"(?:user|assistant|system|attachment)")'))

    def keeps_workspace(self, path, size):
        # The active chain's first record names the workspace; only a new root (an edited
        # first prompt, a compaction boundary) can change which record that is.
        return not appended_matches(path, size, NEW_ROOT)

    def discover(self):
        for path in sorted((self.home / "projects").glob("*/*.jsonl")):
            if re.fullmatch(r"[a-f0-9-]{36}", path.stem):
                yield SessionRef(path.stem, str(path))

    def parse(self, records, ref):
        session = self.session(ref)
        # Claude Code names sessions itself; a user rename wins over its generated title.
        renamed = [t for t in (r.get("customTitle") for r in records if r.get("type") == "custom-title") if isinstance(t, str) and t.strip()]
        named = renamed or [t for t in (r.get("aiTitle") for r in records if r.get("type") == "ai-title") if isinstance(t, str) and t.strip()]
        summaries = set()
        if any(r.get("isMeta") and text((r.get("message") or {}).get("content", "")).startswith("[Imported from OpenAI Codex CLI session") for r in records[:LEADING]):
            session.provenance = {"legacy_import": True}
        # Follow the active leaf's parent chain rather than concatenating branches.
        indexed = {r["uuid"]: r for r in records if r.get("uuid")}
        position = {id(r): i for i, r in enumerate(records)}
        leaf = next((r for r in reversed(records) if r.get("type") in ("user", "assistant")
                     and not r.get("isSidechain") and r.get("uuid")), None)
        # A leaf with an explicit null parent is a new root (an edited first prompt). So is a leaf
        # without the field when the rest of the file is chained: it links to nothing earlier.
        chained = any("parentUuid" in r for r in records)
        if leaf and (leaf.get("parentUuid") in indexed or leaf.get("parentUuid") is None and ("parentUuid" in leaf or chained)):
            every = records
            chain, visited, bridged = [], set(), set()
            while leaf:
                if leaf.get("uuid") in visited:
                    raise SyncError("cycle in Claude parent chain: " + ref.path)
                visited.add(leaf.get("uuid"))
                chain.append(leaf)
                parent = leaf.get("parentUuid")
                # /compact boundaries restart the chain but keep a logical link to prior history.
                if parent is None and leaf.get("subtype") == "compact_boundary":
                    if leaf.get("logicalParentUuid") in indexed and leaf["logicalParentUuid"] not in visited:
                        parent = leaf["logicalParentUuid"]
                    else:
                        # The logical link often names a pending record written after the summary;
                        # the history then ends at the last conversation record before the boundary.
                        parent = next((r["uuid"] for r in reversed(records[:position[id(leaf)]]) if r.get("uuid")
                                       and r["uuid"] not in visited and not r.get("isSidechain")
                                       and r.get("type") in ("user", "assistant", "attachment", "system")), None)
                    if parent is not None:
                        bridged.add(leaf.get("uuid"))
                leaf = indexed.get(parent)
            records = list(reversed(chain))
            if bridged:
                # A bridged boundary's synthetic summary restates history now present in full;
                # an unbridged one's summary is the only account of what came before.
                kept, crossed = [], False
                for r in records:
                    if r.get("subtype") == "compact_boundary":
                        crossed = r.get("uuid") in bridged
                    if not (crossed and r.get("isCompactSummary")):
                        kept.append(r)
                records = kept
            records = with_side_records(records, every)
        host_started = shell_mode = False
        for record in records:
            session.workspace = session.workspace or record.get("cwd", "")
            session.branch = session.branch or record.get("gitBranch", "")
            queued = record.get("attachment") if record.get("type") == "attachment" else None
            if isinstance(queued, dict) and queued.get("type") == "queued_command" and not record.get("isSidechain"):
                origin, prompt = (queued.get("origin") or {}).get("kind"), queued.get("prompt")
                value = text(prompt)
                # SDK-hosted sessions record a typed prompt without any origin.
                if origin == "human" or queued.get("origin") is None and queued.get("commandMode") == "prompt" \
                        and not queued.get("isMeta") and not record.get("isMeta"):
                    # Messages typed mid-turn exist only as queued-command attachments.
                    self.add(session, record, "user", value)
                    # A prompt with pasted images is a list of blocks.
                    for block in prompt if isinstance(prompt, list) else ():
                        if isinstance(block, dict) and block.get("type") in ("image", "document"):
                            self.add(session, record, "attachment", block["type"], data=block)
                elif origin == "auto-continuation" and value.startswith("Goal set: "):
                    # A /goal typed mid-turn is queued as its confirmation.
                    self.add(session, record, "user", "/goal " + value[len("Goal set: "):].strip())
                continue
            if record.get("type") == "system" and record.get("subtype") == "local_command" and not record.get("isSidechain"):
                command = slash_command(text(record.get("content", "")))
                if command:
                    self.add(session, record, "user", command)
                continue
            if record.get("type") == "user" and not record.get("isSidechain"):
                host_started = host_started or record.get("turnOrigin") == "host_synthetic" \
                    or bool(record.get("isMeta")) and (record.get("origin") or {}).get("kind") == "unclassified"
            if record.get("type") not in ("user", "assistant") or record.get("isSidechain") or record.get("isMeta"):
                continue
            if record["type"] == "user" and (record.get("origin") or {}).get("kind") == "task-notification":
                # Harness-injected background task notices are not things the user said.
                continue
            if record.get("isApiErrorMessage") is True:
                # The CLI's own text (a login or limit error), not a reply of the model.
                continue
            message = record.get("message") or {}
            content = message.get("content", "")
            blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
            if not isinstance(blocks, list):
                raise SyncError("invalid Claude message content: " + ref.path)
            # Coalesce adjacent text without moving it across tools or attachments.
            pending = []
            def flush_text():
                nonlocal shell_mode
                value, user = text(pending), record["type"] == "user"
                if user and value.startswith(("<command-name>", "<command-message>")):
                    value = slash_command(value) or value
                # A "!" shell command and its output are a tool step: as user turns they would
                # pass for the latest request.
                shell, result = (SHELL_INPUT.fullmatch(value), SHELL_OUTPUT.fullmatch(value)) if user else (None, None)
                if shell:
                    shell_mode = True
                    self.add(session, record, "tool_call", name="Bash", data={"arguments": {"command": shell.group(1)}})
                    value = ""
                elif result:
                    failed = "Exit code " + result.group(3) if int(result.group(3) or 0) else ""
                    output = "\n".join(part for part in (result.group(1), result.group(2), failed) if part)
                    self.add(session, record, "tool_result", output, name="Bash", data={"output": output})
                    value = ""
                if value and not (user and (value in INTERRUPTED or value.startswith(
                        ("<command-name>", "<local-command", "<system-reminder>", "<task-notification>")))):
                    self.add(session, record, record["type"], value)
                    if record.get("isCompactSummary"):
                        summaries.add(value)
                pending.clear()
            for block in blocks:
                if isinstance(block, str) or isinstance(block, dict) and block.get("type") == "text":
                    pending.append(block)
                    continue
                flush_text()
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "tool_use":
                    self.add(session, record, "tool_call", name=block.get("name"), call_id=block.get("id"), data={"arguments": block.get("input", {})})
                elif kind == "tool_result":
                    self.add(session, record, "tool_result", text(block.get("content")), call_id=block.get("tool_use_id"), data={"output": block.get("content")})
                elif kind in ("image", "document"):
                    self.add(session, record, "attachment", kind, data=block)
            flush_text()
        # An image alone is a prompt too, though it adds no user text, and so is a "!" command.
        if host_started and not shell_mode and not any(e.kind in ("user", "attachment") for e in session.events):
            session.issues.append(HOST_STARTED)
        if named:
            session.title = named[-1].strip()[:100]
            session.user_title = bool(renamed)  # transient: read() records it in provenance
        elif summaries:
            # A compaction summary restates earlier work; it never names this session.
            session.title = choose_title([e.text for e in session.events if e.kind == "user" and e.text not in summaries], session.native_id)
            session.titled = True  # transient: read() must not fall back to the summary
        return session


def with_side_records(chain, every):
    """Records Claude Code writes beside the active chain without abandoning it.

    Parallel tool calls from one API message are chained call to call, and each
    result hangs off its own call, so results (and, when they return out of order,
    whole calls) sit on side branches. A /goal typed during a tool run is likewise
    written as a goal_status/local_command branch off that call. Abandoned branches
    (rewinds and retries) are new prompts or new API messages and stay excluded.
    """
    def blocks(r):
        content = (r.get("message") or {}).get("content")
        return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    included = {r.get("uuid") for r in chain}
    by_uuid = {r.get("uuid"): r for r in every if r.get("uuid")}
    messages = {(r.get("message") or {}).get("id") for r in chain if r.get("type") == "assistant"} - {None}
    side, changed = [], True
    while changed:
        changed = False
        members = chain + side
        calls = {b.get("id") for r in members if r.get("type") == "assistant" for b in blocks(r) if b.get("type") == "tool_use"}
        calls -= {b.get("tool_use_id") for r in members if r.get("type") == "user" for b in blocks(r) if b.get("type") == "tool_result"}
        for r in every:
            if r.get("uuid") in included or r.get("parentUuid") not in included or r.get("isSidechain") or not r.get("uuid"):
                continue
            found = blocks(r)
            if r.get("type") == "assistant":
                # Split from one API message: same message id, or chained directly to an assistant record
                # (a retry would branch from a user or tool-result record instead).
                sibling = (r.get("message") or {}).get("id") in messages or (by_uuid.get(r["parentUuid"]) or {}).get("type") == "assistant"
                keep = sibling and found and all(b.get("type") == "tool_use" for b in found)
            elif r.get("type") == "user":
                keep = found and all(b.get("type") == "tool_result" and b.get("tool_use_id") in calls for b in found)
            else:
                keep = r.get("type") == "system" and r.get("subtype") == "local_command" or \
                    r.get("type") == "attachment" and (r.get("attachment") or {}).get("type") == "goal_status"
            if keep:
                side.append(r)
                included.add(r["uuid"])
                changed = True
    if not side:
        return chain
    position = {id(r): i for i, r in enumerate(every)}
    children = {}
    for r in sorted(side, key=lambda r: position[id(r)]):
        children.setdefault(r["parentUuid"], []).append(r)
    result = []
    def emit(r):
        result.append(r)
        for child in children.get(r.get("uuid"), []):
            emit(child)
    for r in chain:
        emit(r)
    return result


class Muse(Adapter):
    format_name = "journal schema_version=1 / export_schema_version=1"

    def keeps_workspace(self, path, size):
        return Path(path).suffix.lower() != ".json"  # a journal's first metadata wins; an export is rewritten whole

    def discover(self):
        for path in sorted((self.home / "sessions").glob("*/*/*/*/session.jsonl")):
            yield SessionRef(path.parent.name, str(path))

    def parse(self, records, ref):
        session = self.session(ref)
        expanded = []
        for exported in records:
            record = exported.get("envelope", exported)
            if not isinstance(record, dict):
                raise SyncError("invalid Muse export envelope: " + ref.path)
            if "retained_frame" in record:
                try:
                    expanded.extend(loads(c["record_json"]) for c in record["children"])
                except (ValueError, KeyError, TypeError) as exc:
                    raise SyncError("invalid Muse transaction: {}: {}".format(ref.path, exc))
            else:
                expanded.append(record)
        if Path(ref.path).suffix.lower() == ".json":
            native_id = next(((r.get("stream") or {}).get("id") for r in expanded if (r.get("stream") or {}).get("kind") == "session" and (r.get("stream") or {}).get("id")), None)
            if native_id:
                if session.title == session.native_id:
                    session.title = native_id
                session.native_id = native_id
        # Goal continuations and nudges are runs whose prompts the harness wrote, not the user.
        harness_runs = {(r.get("payload", {}).get("event") or {}).get("record", {}).get("run_id") for r in expanded
                        if (r.get("payload", {}).get("event") or {}).get("kind") == "goal_run_binding"
                        and (r["payload"]["event"].get("record") or {}).get("authority_kind") in ("continuation", "progress_nudge")} - {None}
        # A prompt interrupted before any output went back to the composer: the user took it back.
        withdrawn_runs = {r.get("payload", {}).get("run_id") for r in expanded if (r.get("payload", {}).get("event") or {}).get("kind") == "run_retracted"
                          and r["payload"]["event"].get("reason") == "no_output_interrupt_restore"} - {None}
        # A displayed prompt links to its run by run_id, or in current builds by intent_id.
        # Records with neither link to nothing, so they never suppress one another.
        displayed_runs = {r.get("payload", {}).get(field) for r in expanded if (r.get("payload", {}).get("event") or {}).get("kind") == "user_prompt_display"
                          for field in ("run_id", "intent_id")} - {None}
        started_runs = {r.get("payload", {}).get("run_id") for r in expanded if (r.get("payload", {}).get("event") or {}).get("kind") == "started" and "prompt" in r.get("payload", {}).get("event", {})} - {None}
        full_prompts = {r.get("payload", {}).get("run_id"): r["payload"]["event"]["prompt"] for r in expanded
                        if (r.get("payload", {}).get("event") or {}).get("kind") == "started"
                        and isinstance(r["payload"]["event"].get("prompt"), str) and r["payload"]["event"]["prompt"]}
        committed_runs = {r.get("payload", {}).get("run_id") for r in expanded if (r.get("payload", {}).get("event") or {}).get("kind") == "assistant_message_committed"}
        for record in expanded:
            if record.get("schema_version", 1) != 1:
                raise SyncError("unsupported Muse journal schema: " + ref.path)
            payload = record.get("payload") or {}
            event = payload.get("event") or {}
            fact = payload.get("record") or {}
            kind = event.get("kind") or record.get("payload_type") or payload.get("kind")
            if kind in ("runtime.session.metadata", "session.workspace_branch.observed"):
                session.workspace = session.workspace or fact.get("workspace_root", "")
                session.branch = session.branch or (fact.get("reference") or {}).get("name", "")
            elif kind in ("user_prompt_display", "started", "runtime.user_intent.accepted") \
                    and (payload.get("run_id") or payload.get("intent_id")) in harness_runs | withdrawn_runs:
                continue
            elif kind == "runtime.command_intake.received" and fact.get("client_id") == "muse-runtime-goal":
                continue
            elif kind == "inbox_item_queued" and (event.get("source") or {}).get("source") == "goal_control" \
                    and (event.get("source") or {}).get("action") == "set":
                # The objective typed with /goal is recorded only in its goal-control item.
                messages = (event.get("payload") or {}).get("model_user_messages") or []
                objective = next((m.group(1).strip() for m in (re.search(r"<objective>(.*?)</objective>", v, re.S)
                                  for v in messages if isinstance(v, str)) if m), "")
                if objective:
                    self.add(session, record, "user", "/goal " + objective)
            elif kind == "user_prompt_display":
                shown = event.get("prompt", "")
                # The display form collapses pastes to a placeholder; the run's started prompt is complete.
                if re.search(r"\[Pasted Content \d+ chars\]", shown) and full_prompts.get(payload.get("run_id")):
                    shown = full_prompts[payload["run_id"]]
                self.add(session, record, "user", shown)
            elif kind == "started" and event.get("prompt") and payload.get("run_id") not in displayed_runs:
                self.add(session, record, "user", event["prompt"])
            # Current builds link an accepted intent to its run by intent_id rather than run_id. A
            # prompt typed mid-turn can open a run started with an empty prompt, which shows nothing.
            elif kind == "runtime.user_intent.accepted" \
                    and (payload.get("run_id") or payload.get("intent_id")) not in displayed_runs | (set(full_prompts) - {None}):
                value = "\n".join(text(m.get("content", [])) for m in payload.get("model_messages", []))
                self.add(session, record, "user", value)
            elif kind == "runtime.command_intake.received" and not displayed_runs and not started_runs:
                command = fact.get("command") or {}
                self.add(session, record, "user", (command.get("payload") or {}).get("prompt", ""))
            elif kind == "assistant_message_committed":
                self.add(session, record, "assistant", event.get("text", ""))
            # Tool tasks stream output too; only a run's own final output is an assistant reply.
            elif kind == "output" and event.get("final_result") and payload.get("run_id") not in committed_runs \
                    and payload.get("kind") != "task" and not payload.get("task_id"):
                self.add(session, record, "assistant", event.get("chunk", ""))
            elif kind == "assistant_tool_calls_committed":
                for call in event.get("tool_calls", []):
                    self.add(session, record, "tool_call", name=call.get("name"), call_id=call.get("call_id"), data={"arguments": call.get("args", {})})
            elif kind == "tool_result_batch_committed":
                for result in event.get("results", []):
                    value = result.get("text") or ""
                    # An empty result still answers its call.
                    self.add(session, record, "tool_result", value, call_id=result.get("tool_call_id"), data=None if value else {"output": ""})
            elif kind == "tool_output_ref":
                ref_data = event.get("output_ref") or {}
                self.add(session, record, "attachment", ref_data.get("path") or ref_data.get("uri", "tool output"), data=ref_data)
        return session


# Antigravity delivers the result of a background task or subagent as a system message from it.
TASK_MESSAGE = re.compile(r"<SYSTEM_MESSAGE>\s*\[Message\][^\n]*?\bsender=\S[^\n]*?\bcontent=(.*)</SYSTEM_MESSAGE>", re.S)


class Antigravity(Adapter):
    format_name = "step transcripts (USER_INPUT / PLANNER_RESPONSE)"

    def keeps_workspace(self, path, size):
        return True  # the recorded workspace is part of the parse stamp; otherwise the first record wins

    def subagents(self):
        """Ids of conversations an agent started: each has a marker file in its parent's directory."""
        return {path.stem for path in (self.home / "brain").glob("*/.system_generated/subagents/*.json")}

    def discover(self):
        subagents = self.subagents()
        return (ref for ref in self.conversations() if ref.native_id not in subagents)

    def conversations(self):
        """Every conversation, those of subagents too."""
        for directory in sorted((self.home / "brain").glob("*/.system_generated/logs")):
            path = directory / "transcript_full.jsonl"
            if not path.exists():
                path = directory / "transcript.jsonl"
            if path.is_file():
                yield SessionRef(directory.parent.parent.name, str(path))

    def workspaces(self):
        """The workspace the app records for each conversation, by id. Engine.scan stamps each
        parse with its own entry, because these files change with every prompt."""
        mapping = {}
        try:
            # The prompt history names each conversation's workspace, including ones the caches dropped.
            with open(str(self.home / "history.jsonl"), "rb") as stream:
                for line in stream:
                    # This is only a workspace lookup: an undecodable or invalid line is skipped.
                    try:
                        entry = json.loads(line.decode("utf-8").lstrip("\ufeff"))
                    except ValueError:
                        continue
                    if isinstance(entry, dict) and isinstance(entry.get("conversationId"), str) \
                            and isinstance(entry.get("workspace"), str) and entry["workspace"]:
                        mapping.setdefault(entry["conversationId"], entry["workspace"])
        except OSError:
            pass
        try:
            # Every conversation records its own workspace; the latest-per-directory cache refines it.
            metadata = json.loads((self.home / "cache/conversation_metadata.json").read_text(encoding="utf-8-sig"))
            for sid, item in ((metadata or {}).get("conversations") or {}).items():
                uris = ((item or {}).get("summary") or {}).get("WorkspaceURIs") or []
                if isinstance(sid, str) and uris and isinstance(uris[0], str) and uris[0]:
                    mapping[sid] = workspace_path(uris[0])
        except (OSError, ValueError, AttributeError, TypeError, SyncError):
            pass
        try:
            latest = json.loads((self.home / "cache/last_conversations.json").read_text(encoding="utf-8-sig"))
            if isinstance(latest, dict):
                mapping.update({sid: cwd for cwd, sid in latest.items() if isinstance(sid, str) and isinstance(cwd, str)})
        except (OSError, ValueError, AttributeError):
            pass
        return mapping

    def parse(self, records, ref):
        session = self.session(ref)
        mapping = self.workspaces()
        explicit = self.options.get("workspace_map", {})
        mapping.update(explicit)
        session.workspace = mapping.get(ref.native_id, "")
        for record in records:
            if ref.native_id not in explicit:
                paths = record.get("workspacePaths")
                if paths is not None and (not isinstance(paths, list) or any(not isinstance(p, str) for p in paths)):
                    raise SyncError("Antigravity workspacePaths must be an array of strings: " + ref.path)
                session.workspace = session.workspace or record.get("cwd", "") or next(iter(paths or []), "")
            kind = record.get("type")
            tool_output = kind in ("RUN_COMMAND", "CODE_ACTION", "TOOL_RESULT") or record.get("source") == "TOOL" \
                or kind == "GENERIC" and record.get("source") == "MODEL"
            # A command moved to the background leaves its output so far in a RUNNING step.
            if record.get("status") not in (None, "DONE", "ERROR", "CANCELED", "CANCELLED") \
                    and not (tool_output and record["status"] == "RUNNING"):
                continue
            if record.get("truncated_fields"):
                session.issues.append("source truncated fields at step {}".format(record.get("step_index")))
            value = record.get("content", "")
            if kind == "USER_INPUT" and record.get("source", "USER_EXPLICIT") == "USER_EXPLICIT":
                match = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", value, re.S)
                self.add(session, record, "user", match.group(1).strip() if match else value)
            elif kind == "PLANNER_RESPONSE":
                self.add(session, record, "assistant", value)
            elif tool_output:
                self.add(session, record, "tool_result", value, name=kind)
            elif kind == "SYSTEM_MESSAGE":
                match = TASK_MESSAGE.search(value) if isinstance(value, str) else None
                if match:
                    self.add(session, record, "tool_result", match.group(1).strip(), name=kind)
            for call in record.get("tool_calls") or []:
                self.add(session, record, "tool_call", name=call.get("name"), call_id=call.get("id"), data={"arguments": call.get("args", {})})
        if not session.workspace:
            session.issues.append(WORKSPACE_UNKNOWN)
        return session


class Copilot(Adapter):
    format_name = "persisted session events (user.message / assistant.message)"

    def keeps_workspace(self, path, size):
        # The latest session.start or session.resume names the workspace; a resume from another
        # directory appends one.
        return not appended_matches(path, size, SESSION_START)

    def discover(self):
        for path in sorted((self.home / "session-state").glob("*/events.jsonl")):
            yield SessionRef(path.parent.name, str(path))

    def parse(self, records, ref):
        session = self.session(ref)
        calls = set()
        for record in records:
            if record.get("agentId") or record.get("ephemeral"):
                continue
            data = record.get("data") or {}
            kind = record.get("type")
            if kind in ("session.start", "session.resume"):
                context = data.get("context") or {}
                # A resumed session can be recorded without its context; keep what is known.
                cwd = context.get("cwd") or data.get("cwd") or session.workspace
                # Another directory without a branch is outside git: the branch before is another project's.
                session.branch = context.get("branch") or (session.branch if cwd == session.workspace else "")
                session.workspace = cwd
            elif kind in ("user.message", "assistant.message"):
                value = text(data.get("content", ""))
                if kind == "user.message":
                    source = str(data.get("source") or "")
                    # Messages the CLI, a hook or a skill wrote. Another agent's message is one too,
                    # unless it opens the session: then it is the only account of the task.
                    if (value.startswith(("<skill-context", "<system-reminder>")) or data.get("isAutopilotContinuation") is True
                            or source == "system" or source.startswith(("skill-", "instruction-discovery")) or source.endswith("-continuation")
                            or source.startswith("agent-") and any(e.kind == "user" for e in session.events)):
                        continue
                self.add(session, record, kind.split(".")[0], value)
                for attachment in data.get("attachments") or []:
                    self.add(session, record, "attachment", attachment.get("path", "attachment"), data=attachment)
                for call in data.get("toolRequests") or []:
                    calls.add(call.get("toolCallId"))
                    self.add(session, record, "tool_call", name=call.get("name"), call_id=call.get("toolCallId"), data={"arguments": call.get("arguments", {})})
            elif kind == "tool.execution_start" and data.get("toolCallId") not in calls:
                calls.add(data.get("toolCallId"))
                self.add(session, record, "tool_call", name=data.get("toolName"), call_id=data.get("toolCallId"), data={"arguments": data.get("arguments", {})})
            elif kind == "tool.execution_complete":
                result = data.get("result", data.get("error", ""))
                value = result if isinstance(result, str) else text(result)
                self.add(session, record, "tool_result", value, call_id=data.get("toolCallId"), data={"output": result, "success": data.get("success")})
        return session


class FileAdapter(Adapter):
    """A sixth adapter, implemented entirely through the public contract."""
    format_name = "portable session JSON"

    def discover(self):
        if not self.installation.home:
            return  # only a destination: without a home it has no sessions of its own
        for path in sorted(self.home.glob("*")):
            if path.suffix.lower() == ".json" and path.is_file():
                yield SessionRef(path.stem, str(path))

    def read(self, ref):
        try:
            raw = Path(ref.path).read_bytes()
            session = Session.from_dict(loads(raw))
        except (OSError, ValueError) as exc:
            raise SyncError("invalid portable session: {}".format(exc))
        session.harness = self.installation.harness
        session.profile = self.installation.profile
        session.native_id = ref.native_id
        session.source_path = str(Path(ref.path).absolute())
        session.source_sha = digest(raw)
        return session

    def launch(self, context_path):
        command = self.options.get("launch", [])
        return [arg.replace("{context}", str(context_path)) for arg in command]


class CommandAdapter(FileAdapter):
    format_name = "executable adapter protocol v1"
    # time.monotonic() after which requests fail at once (Engine.incoming sets it); None: no deadline.
    deadline = None

    def request(self, operation, **kwargs):
        command = self.options.get("command")
        if not isinstance(command, list) or not command or any(not isinstance(a, str) for a in command):
            raise SyncError("executable adapters require a command argument list")
        timeout = self.options.get("timeout", 30)
        if self.deadline is not None:
            left = self.deadline - time.monotonic()
            if left <= 0:
                raise SyncError("adapter {} skipped: no time left before the start hook must answer".format(self.endpoint))
            timeout = left if timeout is None else min(timeout, left)
        try:
            # Not a pipe: past the timeout Windows waits until every holder of a pipe is gone, and a
            # .cmd wrapper leaves the program it started behind.
            with tempfile.TemporaryFile() as output:
                subprocess.run(command, input=json.dumps(dict(protocol_version=1, operation=operation, **kwargs)).encode("utf-8"),
                               stdout=output, stderr=subprocess.DEVNULL, timeout=timeout, check=True)
                output.seek(0)
                value = loads(output.read())
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            raise SyncError("adapter {} failed: {}".format(self.endpoint, exc))
        if not isinstance(value, dict) or type(value.get("protocol_version")) is not int or value["protocol_version"] != 1:
            raise SyncError("adapter must return protocol_version=1")
        return value

    def discover(self):
        refs = self.request("list").get("sessions")
        if not isinstance(refs, list):
            raise SyncError("adapter list response must contain a sessions array")
        for ref in refs:
            try:
                yield SessionRef(**ref)
            except TypeError as exc:
                raise SyncError("invalid adapter session reference: {}".format(exc))

    def read(self, ref):
        session = Session.from_dict(self.request("read", native_id=ref.native_id, path=ref.path).get("session"))
        session.harness, session.profile = self.installation.harness, self.installation.profile
        session.native_id = ref.native_id
        session.source_path = str(Path(ref.path).absolute())
        return session


BUILTINS = {"codex": Codex, "claude": Claude, "muse": Muse, "agy": Antigravity, "copilot": Copilot}


def get_adapters(installations, config=None, errors=None):
    """Adapters by endpoint. A plugin that cannot be loaded raises, or with an errors list is left
    out and described there, so the other harnesses still sync."""
    config = config or {}
    result = {}
    for installation in installations:
        options = dict(config.get("harnesses", {}).get(installation.harness, {}))
        options.update(next((p for p in config.get("profiles", []) if p.get("name") == installation.profile
                             and p.get("harness") == installation.harness and p.get("enabled", True)), {}))
        result[installation.endpoint] = BUILTINS[installation.harness](installation, options)
    for name, options in config.get("adapters", {}).items():
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", name) or name in result:
            raise SyncError("invalid or duplicate adapter name: " + name)
        installation = Installation(name, "default", str(Path(options["home"]).expanduser()) if options.get("home") else "",
                                    options.get("launch", [""])[0] if options.get("launch") else "", history_exists=True)
        result[name] = (CommandAdapter if "command" in options else FileAdapter)(installation, options)
    enabled = config.get("plugins", [])
    if not enabled:
        return result
    import importlib.metadata  # scans every installed package: only when a plugin is enabled
    entries = importlib.metadata.entry_points()
    entries = entries.select(group="agent_session_sync.adapters") if hasattr(entries, "select") else entries.get("agent_session_sync.adapters", [])
    missing = set(enabled)
    for entry in entries:
        if entry.name in enabled:
            missing.discard(entry.name)
            if entry.name in result:
                raise SyncError("duplicate adapter: " + entry.name)
            try:
                adapter = entry.load()(config)
                if not isinstance(getattr(adapter, "installation", None), Installation):
                    raise SyncError("its factory returned no adapter")
                result[entry.name] = adapter
            except Exception as exc:
                if errors is None:
                    raise
                errors.append("plugin {} not loaded: {}: {}".format(entry.name, type(exc).__name__, exc))
    if errors is not None:
        errors += ["plugin {} is enabled but not installed".format(name) for name in sorted(missing)]
    return result
