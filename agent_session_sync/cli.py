"""CLI entry point. No arguments automatically sync all detected harnesses."""
import argparse
import contextlib
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

from . import __version__, cleanup, codex_app, releases
from .adapters import Antigravity, HOST_STARTED, SessionRef, get_adapters
from .blobs import archive_bytes, blob_dir, compact_archives, internalize, read_archive, write_blob
from .automation import entry_command, setup, shell_command, settings_path
from .discovery import discover, load_config, state_dir
from .engine import Engine, SyncSummary
from .io import (SyncError, atomic_write, json_bytes, loads, normalized_workspace, write_output, digest, resolved_workspace,
                 zstd_available, zstd_first_line)
from .model import Session, markdown, imported_snapshot
from .prune import DEFAULT_RETENTION_DAYS, delete_codex_copies, due as prune_due, mark_pruned, native_from, prune, retention_from
from .render import DEFAULT_BUDGET, HOOK_OUTPUT_LIMITS, fits_hook_output, hook_output_limit, injection_output  # noqa: F401
from .store import Busy, add_pending, has_pending, has_takeable, single_flight, take_pending


class UsageError(Exception):
    pass


class Parser(argparse.ArgumentParser):
    """Raises usage errors so --json callers get them as JSON too."""
    def error(self, message):
        raise UsageError("{}: error: {}".format(self.prog, message), self.format_usage())


def parser():
    common = argparse.ArgumentParser(add_help=False)
    for flag in ("--dry-run", "--json", "--quiet", "--refresh"):
        common.add_argument(flag, action="store_true", default=argparse.SUPPRESS)
    common.add_argument("--config", default=argparse.SUPPRESS)
    common.add_argument("--state-dir", default=argparse.SUPPRESS)
    common.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS)
    root = Parser(description="Automatically share conversations across detected CLI harnesses.", parents=[common])
    root.add_argument("--version", action="version", version=__version__)
    subs = root.add_subparsers(dest="command")
    for name in ("doctor", "discover"):
        subs.add_parser(name, parents=[common], help="detect harnesses and inspect cached installations")
    listing = subs.add_parser("list", parents=[common], help="list portable conversations")
    listing.add_argument("--harness")
    listing.add_argument("--project")
    listing.add_argument("--days", type=float, default=30)
    for name in ("show", "export"):
        command = subs.add_parser(name, parents=[common])
        command.add_argument("session")
        command.add_argument("--project")
        command.add_argument("--format", choices=("json", "markdown"), default="json" if name == "export" else "markdown")
        command.add_argument("--output")
    command = subs.add_parser("import", parents=[common], help="import a portable bundle or native transcript/export")
    command.add_argument("file")
    command.add_argument("--harness", help="source harness for native transcripts; omit for portable JSON")
    command.add_argument("--project")
    command = subs.add_parser("handoff", parents=[common], help="prepare a specific conversation for another harness")
    command.add_argument("session")
    command.add_argument("--to", required=True)
    command.add_argument("--project")
    command.add_argument("--launch", action="store_true")
    command.add_argument("--mode", choices=("auto", "native", "context"), default="auto")
    command.add_argument("--budget", type=int, default=DEFAULT_BUDGET)
    command.add_argument("--note", default="")
    command = subs.add_parser("open", parents=[common], help="open a harness with the latest conversation for this project")
    command.add_argument("harness")
    command.add_argument("--project", default=".")
    command.add_argument("--budget", type=int, default=DEFAULT_BUDGET)
    command = subs.add_parser("sync", parents=[common], help="automatically sync all detected harnesses")
    command.add_argument("--from", dest="source")
    command.add_argument("--to", dest="destination")
    command.add_argument("--to-claude", action="store_true")
    command.add_argument("--to-codex", action="store_true")
    command.add_argument("--project")
    command.add_argument("--days", type=float, default=30)
    command.add_argument("--session")
    command.add_argument("--budget", type=int, default=DEFAULT_BUDGET)
    # Internal: a hook's detached sync, queued for the lock holder when the lock is taken.
    command.add_argument("--queued", action="store_true", help=argparse.SUPPRESS)
    command.add_argument("--for-hook", nargs=3, metavar=("ENDPOINT", "SESSION", "EVENT"), help=argparse.SUPPRESS)
    for name in ("install", "uninstall"):
        command = subs.add_parser(name, parents=[common])
        command.add_argument("--no-cron", action="store_true")
        command.add_argument("--no-hooks", action="store_true")
        command.add_argument("--memories", action="store_true")
        command.add_argument("--purge", action="store_true")
    command = subs.add_parser("prune", parents=[common],
                              help="remove superseded archive snapshots, handoff folders and imported conversation copies")
    command.add_argument("--keep-days", type=float, default=None,
                         help="retention window for archive snapshots and handoff folders (default: retention_days in the "
                              "config, else 3); superseded imports nobody resumed go after an hour (see prune_native_copies)")
    command.add_argument("--compact-store", action="store_true",
                         help="also convert older archives to the current, smaller format and compress the index (one-time conversion)")
    subs.add_parser("clean-imports", parents=[common],
                    help="remove unused imports of conversations that sync leaves out now (see --dry-run)")
    command = subs.add_parser("update", parents=[common], help="update this install to the newest release and refresh its automation")
    command.add_argument("--ref", default=None, help="tag of the release to install instead; with --unsigned, any branch, tag or commit")
    command.add_argument("--unsigned", action="store_true", help="install a --ref that is not a signed release, such as main, the development version")
    command.add_argument("--check", action="store_true", help="only say whether a newer release exists")
    command.add_argument("--memories", action="store_true", help=argparse.SUPPRESS)
    command = subs.add_parser("hook", parents=[common], help="internal lifecycle handler")
    command.add_argument("--harness", required=True)
    command.add_argument("--event", choices=("start", "stop"), required=True)
    # Run the sync inside the hook instead of a detached process.
    command.add_argument("--inline", action="store_true", help=argparse.SUPPRESS)
    return root


def legacy_arguments(argv):
    aliases = {"--install": "install", "--uninstall": "uninstall", "--update": "update"}
    commands = {"doctor", "discover", "list", "show", "export", "import", "handoff", "open", "sync", "prune", "clean-imports",
                "install", "uninstall", "update", "hook"}
    value_options = {"--config", "--state-dir", "--days", "--session", "--project", "--from", "--to", "--budget", "--ref", "--keep-days"}
    index = 0
    while index < len(argv):
        token = argv[index]
        if token in commands or token in ("--help", "-h", "--version", "--"):
            return argv
        if token in aliases:
            return [aliases[token]] + argv[:index] + argv[index + 1:]
        if token in value_options:
            index += 2
        else:
            index += 1
    return ["sync"] + argv


def emit(value, args):
    if args.json:
        write_output(json.dumps(value, ensure_ascii=False, indent=2))
    elif not args.quiet:
        if isinstance(value, str):
            write_output(value)
        elif isinstance(value, list):
            for item in value:
                write_output(item if isinstance(item, str) else json.dumps(item, ensure_ascii=False))
        else:
            write_output(json.dumps(value, ensure_ascii=False, indent=2))


def hook_payload(args):
    """The hook's JSON payload, read from stdin once and validated."""
    payload = getattr(args, "payload", None)
    if payload is None:
        payload = json.loads(getattr(sys.stdin, "buffer", sys.stdin).read())
    if not isinstance(payload, dict):
        raise SyncError("hook payload must be a JSON object")
    for field in ("cwd", "session_id", "sessionId", "conversationId", "transcript_path", "transcriptPath", "source"):
        if payload.get(field) is not None and not isinstance(payload[field], str):
            raise SyncError("hook {} must be a string".format(field))
    if "workspacePaths" in payload and (not isinstance(payload["workspacePaths"], list)
            or any(not isinstance(path, str) for path in payload["workspacePaths"])):
        raise SyncError("hook workspacePaths must be an array of strings")
    return payload


def hook_project(engine, adapter, sid, workspace, event):
    """(project to sync, session key) for a hook of session sid reported at workspace.

    At session start the reported directory is where the session was launched, so it is
    recorded and synced. Later a harness reports its current directory, which follows `cd`
    (Claude's Bash tool), so the workspace already recorded for the session wins.
    """
    key = "{}:{}:{}".format(adapter.installation.harness, adapter.installation.profile, sid)
    if event == "start":
        engine.store.notify_workspace(adapter.endpoint, sid, workspace)
        return workspace, key
    known = engine.store.last_workspace(key)
    # Before the session is first parsed, the workspace its start hook recorded still counts.
    own = (known[2] if known and known[2] else "") or engine.store.workspace(adapter.endpoint, sid)
    if not own:
        engine.store.notify_workspace(adapter.endpoint, sid, workspace)
    return own or workspace, key


def request_sync(engine, args, project, adapter, sid):
    """Sync after a hook: inline (tests, --inline, --dry-run) or as a request for a detached sync."""
    if getattr(args, "inline", True) or getattr(args, "dry_run", False):
        engine.sync(project=project, fresh=["{}:{}:{}".format(adapter.installation.harness, adapter.installation.profile, sid)] if sid else None)
    else:
        engine.deferred = {"project": project, "hook": [adapter.endpoint, sid or "", args.event]}


def hook_target(adapters, args, payload):
    """(adapter, workspace, session id, transcript) a hook acts for, or None when it has nothing to do.

    Needs no lock or index: only the adapters, their settings paths and the payload.
    """
    adapter = adapters.get(args.harness)
    if adapter is None:
        return None
    transcript = payload.get("transcript_path") or payload.get("transcriptPath")
    shared = [a for a in adapters.values() if a.installation.harness == adapter.installation.harness
              and settings_path(a).resolve() == settings_path(adapter).resolve()]
    if len(shared) > 1:
        matching = []
        if transcript:
            for candidate in shared:
                try:
                    Path(transcript).expanduser().resolve().relative_to(candidate.home.expanduser().resolve())
                    matching.append(candidate)
                except ValueError:
                    pass
        if matching:
            longest = max(len(str(a.home.resolve())) for a in matching)
            matching = [a for a in matching if len(str(a.home.resolve())) == longest]
        if len(matching) != 1:
            print("agent-session-sync: shared hook cannot identify the active profile; use separate profile settings or `open harness@profile`", file=sys.stderr)
            return None
        adapter = matching[0]
    if adapter.installation.harness == "agy" and transcript:
        # Antigravity shares its global hook file with desktop/IDE surfaces.
        try:
            Path(transcript).expanduser().resolve().relative_to(adapter.home.expanduser().resolve())
        except ValueError:
            return None
    workspace = payload.get("cwd") or next(iter(payload.get("workspacePaths", [])), "")
    if not workspace:
        return None
    sid = payload.get("session_id") or payload.get("sessionId") or payload.get("conversationId") or ""
    if isinstance(adapter, Antigravity) and sid in adapter.subagents():
        return None  # a subagent's conversation is part of its parent's (see Antigravity.discover)
    # Stored workspaces keep their spelling (launch cwd, Claude project names); only comparisons normcase.
    return adapter, resolved_workspace(workspace), sid, transcript


def hook_skips(args, payload):
    """Startup injection must not alter an explicit resume, fork, or compaction; subagents are not sessions."""
    return (args.event == "start" and payload.get("source") in ("resume", "compact", "fork", "clear", "new")) \
        or bool(payload.get("agent_id") or payload.get("agentId"))


def may_inject(config, adapter, args, payload):
    """A start hook of a context harness with injection enabled (before reading its transcript)."""
    return (args.event == "start" and not adapter.native_import and not hook_skips(args, payload)
            and config.get("auto_handoff", True) and adapter.options.get("auto_handoff", True))


def existing_session(adapter, sid, transcript):
    """The session a start hook reports, as its harness has recorded it so far (or None)."""
    if sid and transcript and Path(transcript).is_file():
        return adapter.read(SessionRef(sid, transcript))
    return None


def has_turns(session):
    """The session already has turns of its own (a reply, a tool step, or a second prompt)."""
    return session is not None and (any(e.kind in ("assistant", "tool_call", "tool_result") for e in session.events)
                                    or sum(e.kind == "user" for e in session.events) > 1)


def injects(config, adapter, args, payload, existing):
    """may_inject, for a session that has no turns of its own yet."""
    return may_inject(config, adapter, args, payload) and not has_turns(existing)


LAUNCH_SECONDS = 120


def drop_launch_record(engine, adapter, project):
    key = "launching:" + adapter.endpoint
    row = engine.store.db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
    try:
        _, workspace, started = json.loads(row[0]) if row else (None, None, 0)
        fresh = row and time.time() - float(started) < LAUNCH_SECONDS and workspace == normalized_workspace(project)
    except (ValueError, TypeError, SyncError):
        fresh = False
    if fresh:
        engine.store.db.execute("DELETE FROM metadata WHERE key=?", (key,))
        engine.store.db.commit()


def launched_transfer(engine, adapter, project, existing):
    """The transfer an explicit open / handoff --launch started this session with, if any.

    Recognized from the launch prompt when the harness has already recorded it (clearing the
    launch record), else from the launch record `execute` leaves for the destination just
    before starting the harness: consumed only by a session with no turns of its own, within
    LAUNCH_SECONDS, in the launch's workspace.
    """
    key = "launching:" + adapter.endpoint
    if existing is not None and existing.provenance.get("context"):
        transfer = engine.store.transfer(existing.provenance.get("transfer_id", ""))
        if Engine.launched(existing, transfer):
            row = engine.store.db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
            if row and transfer["id"] in row[0]:
                engine.store.db.execute("DELETE FROM metadata WHERE key=?", (key,))
                engine.store.db.commit()
            return transfer["id"]
    if has_turns(existing) or existing is not None and any(e.kind == "user" for e in existing.events):
        # A session whose first recorded prompt is not the launch prompt is not the one launched.
        return None
    row = engine.store.db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
    if not row:
        return None
    try:
        launch, workspace, started = json.loads(row[0])
        fresh = time.time() - float(started) < LAUNCH_SECONDS and workspace == normalized_workspace(project)
    except (ValueError, TypeError, SyncError):
        launch, fresh = None, False
    if fresh:
        engine.store.db.execute("DELETE FROM metadata WHERE key=?", (key,))
        engine.store.db.commit()
        return launch
    return None


class Uninstalled(Exception):
    """The installation was purged while this process waited for the lock."""


def config_removed(args):
    """Whether the configuration this process started with was removed while it waited for the
    lock (uninstall --purge): it must not recreate the state that was purged."""
    selected = getattr(args, "config", None) or os.environ.get("AGENT_SESSION_SYNC_CONFIG")
    return bool(selected) and not os.path.exists(os.path.expanduser(selected))


def hook(engine, args, target=None):
    payload = hook_payload(args)
    target = target or hook_target(engine.adapters, args, payload)
    if target is None:
        return {}
    adapter, workspace, sid, transcript = target
    project = hook_project(engine, adapter, sid, workspace, args.event)[0] if sid else workspace
    if hook_skips(args, payload):
        return {}
    # The recorded session is parsed once, for both the launch check and the injection check.
    existing, unreadable = None, False
    if may_inject(engine.config, adapter, args, payload):
        try:
            existing = existing_session(adapter, sid, transcript)
        except (SyncError, OSError, ValueError) as exc:
            # A session with a transcript already has content: a launched one is recognized later
            # by the marker of its launch prompt, so the launch record is left alone too.
            unreadable = True
            print("agent-session-sync hook: {}".format(exc), file=sys.stderr)
    launch = None
    if not unreadable and may_inject(engine.config, adapter, args, payload):
        launch = launched_transfer(engine, adapter, project, existing)
    elif unreadable:
        # Nor may the next new session take the record: drop a fresh one for this workspace.
        drop_launch_record(engine, adapter, project)
    if launch:
        # An explicit open / handoff --launch already carries its context: inject nothing more,
        # and bind the session to the launched transfer.
        if sid:
            engine.store.db.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", ("binding:{}:{}".format(adapter.endpoint, sid), launch))
            engine.store.db.commit()
        request_sync(engine, args, project, adapter, sid)
        return {}
    if unreadable or not injects(engine.config, adapter, args, payload, existing):
        # Native mirrors are available in their normal resume picker.
        request_sync(engine, args, project, adapter, sid)
        return {}
    # A harness that drops a larger answer gets a context sized to fit (see injection_budget).
    item = engine.incoming(adapter.endpoint, project, sid)
    if not item:
        request_sync(engine, args, project, adapter, sid)
        return {}
    context = Path(item["context"]).read_text(encoding="utf-8-sig")
    output = injection_output(adapter, context)
    if not fits_hook_output(adapter, context):
        # The harness would discard it: inject nothing, and bind nothing it never received.
        print("agent-session-sync hook: the context exceeds {}'s {}-byte hook output; nothing injected".format(
            adapter.installation.harness, hook_output_limit(adapter)), file=sys.stderr)
        request_sync(engine, args, project, adapter, sid)
        return {}
    if sid:
        engine.store.db.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)",
                                ("binding:{}:{}".format(adapter.endpoint, sid), item["id"]))
        engine.store.db.commit()
    request_sync(engine, args, project, adapter, sid)
    return output


REFERENCES_SECONDS = 15


def codex_delete(adapters, servers=None):
    """A prune deleter that removes a superseded Codex import with `codex delete`, which also
    drops it from Codex's own thread index. It needs no credentials or network.

    `codex delete` acts on a thread id across the whole Codex home, so it runs only when the
    file prune checked is the only rollout of that id (none resumed elsewhere or archived)
    and Codex's index shows no turn or archive beyond the import's own.

    servers: a dict to delete through one app server per home instead, for many threads (see
    codex_app.delete_thread); each `codex delete` starts Codex anew.
    """
    # Per Codex home, (when it was read, the state of the folders new rollouts go to, thread ids): a
    # fork can be made meanwhile.
    references = {}

    def delete(destination, native_id, path, check=False, gone=(), still=lambda: True):
        adapter = adapters.get(destination)
        if adapter is None or adapter.installation.harness != "codex" or not adapter.installation.executable:
            return False
        home = adapter.home.expanduser().resolve()
        try:
            target = Path(path).resolve()
            target.relative_to((home / "sessions").resolve())
            # Compressed (.jsonl.zst) copies are the same thread: Codex compresses cold rollouts.
            copies = {p.resolve() for p in (home / "sessions").glob("**/rollout-*" + native_id + ".jsonl*")}
            copies |= {p.resolve() for p in (home / "archived_sessions").glob("**/*" + native_id + ".jsonl*")}
            # A dry run sees the plain twins its prune would remove first as removed.
            copies -= {Path(p).resolve() for p in gone}
        except (OSError, ValueError, RuntimeError):
            return False
        # Exactly one copy: a plain file beside its .zst twin may differ from it (a continuation).
        if len(copies) != 1 or not copies <= {target, Path(str(target) + ".zst")}:
            return False
        folders = newest_folders(home)
        known = references.get(str(home))
        if known is None or known[1] != folders or time.monotonic() - known[0] > REFERENCES_SECONDS:
            known = references[str(home)] = (time.monotonic(), folders, codex_references(home))
        needed = known[2]
        if needed is None or codex_thread_used(home, native_id, target, needed):
            return False
        if check:
            return True  # a dry run asks only whether the copy could go
        if servers is not None:
            deleted = codex_app.delete_thread(servers, adapter.installation.executable, home, native_id, still)
            if deleted is not None:
                return deleted
        if not still():
            return False
        try:
            result = subprocess.run([adapter.installation.executable, "delete", "--force", native_id],
                                    env=codex_app.environment(adapter.installation.executable, home), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0
    return delete


UUID_BYTES = re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def newest_folders(home):
    """Modification times of the folders Codex starts rollouts in now: a new one changes them."""
    times = []
    for days in (-1, 0, 1):  # its local date, which can turn meanwhile
        folder = home / "sessions" / time.strftime("%Y/%m/%d", time.localtime(time.time() + days * 86400))
        try:
            times.append(folder.stat().st_mtime_ns)
        except OSError:
            times.append(None)
    return times


def codex_references(home):
    """Thread ids that a rollout's first record (its session_meta) names besides its own: a fork
    names the thread it was forked from (history_base, forked_from_id), and Codex deletes that thread
    although the fork needs it. Over-inclusion only keeps more threads. None: a rollout could not be
    read, so any thread may be needed."""
    found = set()
    for folder in ("sessions", "archived_sessions"):
        for path in (home / folder).glob("**/rollout-*.jsonl*"):
            if not path.name.endswith((".jsonl", ".jsonl.zst")):
                continue
            try:
                if path.suffix == ".zst":
                    line = zstd_first_line(path, 4 << 20)
                else:
                    with path.open("rb") as stream:
                        line = stream.readline(4 << 20)
            except SyncError:
                if zstd_available():
                    continue  # damaged: Codex cannot read this thread either
                return None
            except OSError:
                return None
            own = re.search(r"([0-9a-f-]{36})\.jsonl", path.name)
            found.update(m.decode() for m in UUID_BYTES.findall(line) if not own or m.decode() != own.group(1))
    return found


def codex_thread_used(home, native_id, target, references=None):
    """Whether Codex shows the thread was used beyond the import: renamed (session_index.jsonl
    or a name), archived, pinned, filed into a section or project, pointing at another rollout,
    holding more than the import's single turn, or with queued messages, goals, attachments or
    spawned threads of its own.

    Anything missing or unreadable counts as used, so an unknown layout never allows a delete.
    """
    state, history = codex_app.newest_database(home, "state_*.sqlite"), codex_app.newest_database(home, "thread_history_*.sqlite")
    if state is None:
        return True
    try:
        names = home / "session_index.jsonl"
        if names.exists():
            with names.open("rb") as stream:
                for line in stream:
                    try:
                        if json.loads(line).get("id") == native_id:
                            return True
                    except (ValueError, AttributeError):
                        return True
        with contextlib.closing(sqlite3.connect(state.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM threads WHERE id=?", (native_id,)).fetchone()
        if row is not None:
            row = dict(row)
            if row.get("rollout_path") and Path(row["rollout_path"]).resolve() not in (target, Path(str(target) + ".zst")):
                return True
            if any(row.get(field) for field in ("archived", "name", "is_pinned", "thread_section_id", "project_id")):
                return True
        with contextlib.closing(sqlite3.connect(state.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            # A side chat attached to this thread depends on it.
            if any(column[1] == "attached_thread_parent_id" for column in db.execute("PRAGMA table_info(threads)")) and \
                    db.execute("SELECT 1 FROM threads WHERE attached_thread_parent_id=? LIMIT 1", (native_id,)).fetchone():
                return True
        if references is None:
            references = codex_references(home)
        if references is None or native_id in references:
            return True  # a fork depends on it, or may
        if history is not None:
            with contextlib.closing(sqlite3.connect(history.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
                turns = db.execute("SELECT count(*) FROM thread_turns WHERE thread_id=?", (native_id,)).fetchone()[0]
            if turns > 1:
                return True
        # State only Codex keeps for a thread, which `codex delete` would remove with it. A table a
        # Codex version does not have holds none of it; any other error still counts as used.
        for pattern, table, query in (
                ("queue_*.sqlite", "queued_items", "SELECT 1 FROM queued_items WHERE thread_id=? LIMIT 1"),
                ("goals_*.sqlite", "thread_goals", "SELECT 1 FROM thread_goals WHERE thread_id=? LIMIT 1"),
                ("state_*.sqlite", "thread_attachments", "SELECT 1 FROM thread_attachments WHERE thread_id=? LIMIT 1"),
                ("state_*.sqlite", "thread_spawn_edges",
                 "SELECT 1 FROM thread_spawn_edges WHERE parent_thread_id=?1 OR child_thread_id=?1 LIMIT 1")):
            database = codex_app.newest_database(home, pattern)
            if database is None:
                continue
            with contextlib.closing(sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                    continue
                if db.execute(query, (native_id,)).fetchone():
                    return True
    except (sqlite3.Error, OSError, ValueError):
        return True
    return False


def auto_prune(engine, directory, config, args):
    """Hourly retention after a scheduled sync. A failure is reported but never fails the sync.

    Returns what is left to do once the sync lock is released, or None: each `codex delete` takes
    seconds, and a session starting meanwhile would get no context."""
    days = retention_from(config)
    if args.dry_run or days is None or not prune_due(engine.store):
        return None
    copies = []
    try:
        report = prune(engine.store, directory, days, native=native_from(config), codex_copies=copies)
        mark_pruned(engine.store)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print("agent-session-sync: prune skipped: {}".format(exc), file=sys.stderr)
        return None
    delete = codex_delete(engine.adapters)

    def finish():
        try:
            delete_codex_copies(directory, copies, delete, report)
        except (OSError, ValueError, sqlite3.Error) as exc:
            print("agent-session-sync: prune stopped: {}".format(exc), file=sys.stderr)
        if args.verbose and not args.json:
            print("pruned {} handoff folder(s), {} archive snapshot(s), {} image blob(s), {} superseded import(s), {:.1f} MB".format(
                report["handoffs_removed"], report["archives_removed"], report["blobs_removed"],
                report["native_copies_removed"], report["bytes_freed"] / 1e6), file=sys.stderr)
    return finish


# Every scheduled run and hook-started sync appends to these. A log over the cap keeps its tail.
LOGS = ("sync.log", "memory-sync.log")
LOG_CAP = 1 << 20
LOG_TAIL = 256 << 10


def trim_logs(directory):
    """Cut an oversized log to its last lines, in place: running syncs hold it open for appending,
    so a renamed log would keep growing under its new name (and cannot be renamed on Windows)."""
    for name in LOGS:
        try:
            with (Path(directory) / name).open("r+b") as stream:
                if stream.seek(0, os.SEEK_END) <= LOG_CAP:
                    continue
                stream.seek(-LOG_TAIL, os.SEEK_END)
                tail = stream.read()
                tail = tail[tail.find(b"\n") + 1:]
                stream.seek(0)
                stream.write(tail)
                stream.truncate()
        except OSError:
            continue


def own_log_handle(directory):
    """Reopen a log this process inherited as its stderr. On Windows append mode belongs to the
    process that opened the file: after a trim, the inherited handle would write at its old
    position and leave a gap of zero bytes before it."""
    for name in LOGS:
        path = Path(directory) / name
        try:
            if os.path.samestat(os.fstat(2), os.stat(str(path))):
                handle = os.open(str(path), os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0))
                try:
                    os.dup2(handle, 2)
                finally:
                    os.close(handle)
        except (OSError, ValueError):
            continue


REPORTED_KEY = "reported_errors"
REPORT_AGAIN_SECONDS = 86400


def report_errors(engine, args):
    """Print a run's errors. A scheduled or hook-started sync (--quiet) runs every few minutes and
    would repeat a standing error, such as a transcript over the read limit, each time: it prints
    one once a day. The exit status always tells that there were errors."""
    errors = engine.errors
    if sys.stderr is None:
        return  # the Windows scheduled task runs without one: a hook's sync, which has the log, reports them
    if errors and args.command == "sync" and args.quiet and not args.dry_run:
        now = time.time()
        try:
            row = engine.store.db.execute("SELECT value FROM metadata WHERE key=?", (REPORTED_KEY,)).fetchone()
            known = {k: at for k, at in json.loads(row[0]).items() if 0 <= now - at < REPORT_AGAIN_SECONDS} if row else {}
        except (ValueError, TypeError, AttributeError):
            known = {}
        fresh = {digest(error.encode("utf-8", "replace")): error for error in errors}
        fresh = {key: error for key, error in fresh.items() if key not in known}
        errors = list(fresh.values())
        if fresh:
            known.update({key: now for key in fresh})
            engine.store.db.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", (REPORTED_KEY, json.dumps(known)))
            engine.store.db.commit()
    for error in errors:
        print("agent-session-sync: " + error, file=sys.stderr)


def execute(args):
    config = load_config(args.config)
    # Absolute, so a detached sync started in the state directory finds the same one.
    directory = (Path(args.state_dir).expanduser() if args.state_dir else state_dir()).absolute()
    if args.command == "update":
        return update(args)
    scheduled = args.command == "sync" and args.quiet and not args.dry_run and config.get("auto_update") is not False
    try:
        status = run_command(args, config, directory)
    except Exception:
        if scheduled:  # a newer release may fix what stopped this one
            releases.self_update(directory, managed_prefix)
        raise
    if scheduled and not config_removed(args):
        releases.self_update(directory, managed_prefix)
    return status


def run_command(args, config, directory):
    installations = discover(config, args.refresh, args.dry_run, directory,
                             probe=args.refresh or args.command in ("doctor", "discover"))
    args.plugin_errors = []
    adapters = get_adapters(installations, config, args.plugin_errors)
    if args.command != "sync":  # sync reports these with its engine's errors (see run_locked)
        for error in args.plugin_errors:
            print("agent-session-sync: " + error, file=sys.stderr)
    else:
        own_log_handle(directory)
    if args.command in ("doctor", "discover"):
        report = [dict(asdict(i), endpoint=i.endpoint, mode="native + context" if adapters[i.endpoint].native_import else "context",
                       format=adapters[i.endpoint].format_name) for i in installations]
        updates = releases.status(directory, managed_prefix) if args.command == "doctor" else None
        if args.json:
            emit(dict({"installations": report, "cache": str(directory / "discovery.json"), "cache_ttl_seconds": 86400},
                      **{"updates": updates} if updates else {}), args)
        else:
            emit(["{}: {} | {} | {}".format(i["endpoint"], i["executable"] or "not installed", i["version"], i["mode"]) for i in report]
                 + ([releases.describe(updates)] if updates else []), args)
        return 0
    if args.command in ("install", "uninstall"):
        changes = setup(adapters, directory, config, args.config, args.command == "uninstall", args.dry_run,
                        args.no_cron, args.no_hooks, args.memories, args.purge)
        if not args.dry_run and not (args.command == "uninstall" and args.purge):
            hand_on_pending(args, directory)
        emit({"dry_run": args.dry_run, "changes": changes} if args.json else changes or ("Nothing to remove." if args.command == "uninstall" else "Automation already configured."), args)
        return 0
    if args.command == "hook":
        return run_hook(args, adapters, config, directory)
    if args.command == "clean-imports":
        return clean_imports(args, adapters, config, directory)
    queued = args.command == "sync" and args.queued and not args.dry_run
    args.engine_ready = False
    args.after_release, args.codex_imports = [], {}

    def list_imports():
        everything = args.command == "sync" and not any((args.project, args.session, args.source, args.to_codex, args.queued))
        codex_app.list_imports(directory, adapters, config, args.codex_imports, everything)
    try:
        status, pending_launch = run_locked(args, adapters, config, directory, QUEUED_LOCK_WAIT if queued else 0)
    except Busy:
        if not queued:
            raise
        # Queue the request, then try once more: the holder may have released the lock
        # (and checked the queue) while this process was still waiting.
        if config_removed(args):
            return 0  # uninstalled while waiting: queue nothing into the purged state
        if args.project or args.for_hook:
            add_pending(directory, {"project": args.project, "hook": args.for_hook})
        status = drain_after_release(args, adapters, config, directory)
        list_imports()
        return status
    except Exception:
        # This process held the lock and failed after its engine was ready: requests queued
        # meanwhile go to a detached sync, which can take them. A failure to open the index (or a
        # drain-only sync's own failure) is not handed on: a successor would fail the same way.
        drain_only = queued and not args.project and not args.for_hook
        if not args.dry_run and args.engine_ready and not drain_only:
            hand_on_pending(args, directory)
        raise
    try:
        for step in args.after_release:
            step()
    except Exception:
        if not args.dry_run:
            hand_on_pending(args, directory)  # requests queued meanwhile must not wait for the next hook
        raise
    if not args.dry_run:
        if args.command == "sync":
            status = max(status, drain_after_release(args, adapters, config, directory))
        else:
            # Requests queued while this command held the lock; a detached sync takes them.
            hand_on_pending(args, directory)
        if not pending_launch:  # Codex lists what it opens itself
            list_imports()
    if pending_launch:
        # Ctrl-C belongs to the interactive harness. A no-op handler (unlike SIG_IGN)
        # is reset to the default in the child on exec.
        previous = signal.signal(signal.SIGINT, lambda signum, frame: None)
        try:
            return subprocess.call(pending_launch[0], cwd=pending_launch[1])
        finally:
            signal.signal(signal.SIGINT, previous)
    return status


# A hook answers its harness quickly: it waits this long for the lock, then hands its sync on.
HOOK_LOCK_WAIT = 1
# A start hook that may inject context waits longer, since a missed lock means no injection.
INJECTION_LOCK_WAIT = 10
QUEUED_LOCK_WAIT = 2


def run_hook(args, adapters, config, directory):
    """Answer a lifecycle hook: inject context when due; the sync itself runs detached."""
    args.payload = hook_payload(args)
    target = hook_target(adapters, args, args.payload)
    if target is None:
        write_output(json.dumps({}))
        return 0
    if args.inline or args.dry_run:
        with single_flight(directory, args.dry_run):
            engine = Engine(adapters, directory, args.dry_run, config)
            try:
                write_output(json.dumps(hook(engine, args, target), ensure_ascii=False))
            finally:
                engine.close()
        return 0
    adapter, workspace, sid, transcript = target
    injecting = may_inject(config, adapter, args, args.payload)
    output, request, ready = {}, None, False
    fallback = None if hook_skips(args, args.payload) else {"project": workspace, "hook": [adapter.endpoint, sid, args.event]}
    try:
        with single_flight(directory, wait=INJECTION_LOCK_WAIT if injecting else HOOK_LOCK_WAIT):
            engine = None
            try:
                if config_removed(args):
                    raise Uninstalled()
                engine = Engine(adapters, directory, False, config)
                ready = True
                output = hook(engine, args, target)
                request = engine.deferred
            except Uninstalled:
                output, request = {}, None  # uninstalled while waiting: nothing to sync or recreate
            except Exception as exc:
                # Fail open, but the session still gets its sync and the queue is still handed on.
                print("agent-session-sync hook: {}".format(exc), file=sys.stderr)
                output, request = {}, fallback
            finally:
                if engine is not None:
                    engine.close()
    except Busy:
        # A sync is running: hand it this hook's sync. Nothing is injected without the lock,
        # because only the index can say whether the injection is still due (see incoming).
        request = None if config_removed(args) else fallback
    write_output(json.dumps(output, ensure_ascii=False))
    # Nothing may fail after the answer is written: the harness reads exactly one JSON object.
    if request:
        try:
            spawn_sync(args, directory, request)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print("agent-session-sync hook: detached sync not started: {}".format(exc), file=sys.stderr)
            try:
                add_pending(directory, request)
            except OSError:
                pass
    elif ready:
        hand_on_pending(args, directory)
    return 0


# A drain-only sync started by another one is a generation; past this many the queue waits
# for the next hook or scheduled sync, so no failure can start an endless chain of processes.
HAND_ON_DEPTH = 3


def hand_on_depth():
    try:
        return max(0, int(os.environ.get("AGENT_SESSION_SYNC_HAND_ON") or 0))
    except ValueError:
        return HAND_ON_DEPTH


def hand_on_pending(args, directory):
    """After holding the lock without syncing, hand queued requests to a drain-only sync."""
    depth = hand_on_depth()
    if depth >= HAND_ON_DEPTH:
        return
    try:
        if has_takeable(directory):
            spawn_sync(args, directory, {}, depth + 1)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass


def spawn_sync(args, directory, request, depth=0):
    """Start `sync` for a hook's request in a detached process that outlives the hook.

    An empty request only takes the queued requests (see run_locked); depth counts the
    drain-only generations that led to it (see HAND_ON_DEPTH).
    """
    command = entry_command() + ["--state-dir", str(directory)]
    config = args.config or os.environ.get("AGENT_SESSION_SYNC_CONFIG")
    if config:
        command += ["--config", str(Path(config).expanduser().absolute())]
    command += ["sync", "--quiet", "--queued"]
    if request.get("project"):
        command += ["--project", request["project"]]
    if request.get("hook"):
        command += ["--for-hook"] + list(request["hook"])
    options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "close_fds": True,
               "cwd": str(directory), "env": dict(os.environ, AGENT_SESSION_SYNC_HAND_ON=str(depth))}
    if os.name == "nt":
        # A hidden console of its own, which console programs the sync starts inherit.
        options["creationflags"] = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    log = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        log = open(str(directory / "sync.log"), "ab")
        options["stderr"] = log
    except OSError:
        pass
    try:
        # No pipe of the hook's is inherited, so the harness never waits for this process.
        subprocess.Popen(command, **options)
    finally:
        if log is not None:
            log.close()


def resolve_request(engine, request):
    """(project, fresh session keys) for a queued or deferred sync request; (None, None)
    for one that names nothing, which is ignored rather than run as a full sync."""
    project = request.get("project") or None
    hook_info = request.get("hook")
    if project and isinstance(hook_info, list) and len(hook_info) == 3 and all(isinstance(x, str) for x in hook_info):
        endpoint, sid, event = hook_info
        adapter = engine.adapters.get(endpoint)
        if adapter is not None and sid:
            project, key = hook_project(engine, adapter, sid, project, event)
            return project, [key]
    return project, None


def drain_pending(engine, directory, args):
    """Run the sync requests queued while this process held the lock: (results, requests taken)."""
    results, taken = [], 0
    for _ in range(3):
        try:
            requests = take_pending(directory)
        except OSError as exc:
            engine.errors.append("queued syncs: {}".format(exc))
            break
        if not requests:
            break
        taken += len(requests)
        for request in requests:
            try:
                project, fresh = resolve_request(engine, request)
                if project is None:
                    continue
                # The default budget, as the hook's own detached sync would use: not the drainer's.
                results += engine.sync(project=project, fresh=fresh)
            except (OSError, SyncError, ValueError, sqlite3.Error) as exc:
                engine.errors.append("queued sync {}: {}".format(request.get("project"), exc))
    return results, taken


def clean_imports(args, adapters, config, directory):
    """See cleanup. It takes no lock, and prints each copy as it goes."""
    servers = {}

    def tell(entry):
        write_output("{}  {}  {:.1f} KB  {} ({}): {}".format(entry["destination"], entry["native_id"], entry["bytes"] / 1e3,
                                                             entry["source"], entry["reason"], " ".join(entry["title"].split())[:60]))
    try:
        report = cleanup.clean(directory, adapters, codex_delete(adapters, servers), args.dry_run,
                               tell=None if args.json or args.quiet else tell, harnesses=native_from(config))
    finally:
        for server in servers.values():
            if server is not None:
                server.close()
    emit(report if args.json else "{} {} unused import(s), {:.1f} MB; kept {} that changed, are recent or may be in use".format(
        "Would remove" if args.dry_run else "Removed", len(report["removed"]), report["bytes_freed"] / 1e6, len(report["kept"])), args)
    return 0


def drain_after_release(args, adapters, config, directory):
    """Requests queued after the last drain but before the lock was released."""
    status = 0
    for _ in range(3):
        if not has_pending(directory):
            break
        try:
            with single_flight(directory):
                if config_removed(args):
                    return status  # uninstalled meanwhile: nothing to drain, nothing to recreate
                engine = Engine(adapters, directory, False, config)
                engine.codex_imports = args.codex_imports
                try:
                    taken = drain_pending(engine, directory, args)[1]
                    report_errors(engine, args)
                    status = max(status, 1 if engine.errors else 0)
                finally:
                    engine.close()
        except Busy:
            break  # the new holder takes them
        if not taken:
            break  # what is left cannot be taken (unreadable): a successor would not do better
    else:
        hand_on_pending(args, directory)  # still arriving after three productive rounds: continue detached
    return status


def newest_foreign(engine, project, destination):
    """The project's newest conversation from another harness. It is chosen from the sync summaries,
    so only that one is decoded; a summary that no longer matches falls back to a full scan."""
    def pick(sessions):
        return next((s for s in sessions if s.endpoint != destination and HOST_STARTED not in getattr(s, "issues", ())), None)
    session = pick(engine.scan(project=project, _summary_sources={}))
    if not isinstance(session, SyncSummary):
        return session
    try:
        return engine.load_sync_summary(session)
    except SyncError:
        return pick(engine.scan(project=project))


def run_locked(args, adapters, config, directory, wait=0):
    pending_launch = None
    with single_flight(directory, args.dry_run, wait):
        if config_removed(args):
            raise SyncError("the configuration was removed while waiting for the sync lock (uninstalled?); nothing done")
        engine = Engine(adapters, directory, args.dry_run, config)
        engine.codex_imports = args.codex_imports
        if args.command == "sync":
            engine.errors += args.plugin_errors
        args.engine_ready = True
        try:
            if args.command == "list":
                sessions = engine.scan(args.project, args.harness, args.days)
                emit([s.to_dict() for s in sessions] if args.json else ["{}  {}  [{}]".format(s.key, s.title, s.workspace or "workspace unknown") for s in sessions], args)
            elif args.command in ("show", "export"):
                session = engine.select(args.session, args.project)
                data = json_bytes(session.to_dict()) if args.format == "json" or args.json else markdown(session).encode("utf-8")
                if args.output:
                    if not args.dry_run:
                        # An explicitly named output path is the user's to replace.
                        atomic_write(args.output, data, replace=True)
                    emit({"output": args.output, "dry_run": args.dry_run}, args)
                else:
                    write_output(data.decode("utf-8"), end="")
            elif args.command == "import":
                if args.harness:
                    if args.harness not in adapters:
                        raise SyncError("unknown harness: " + args.harness)
                    session = adapters[args.harness].read(SessionRef(Path(args.file).stem, args.file))
                    source_sha = session.source_sha
                else:
                    raw = Path(args.file).read_bytes()
                    # An archive file of any version can be imported; its blobs resolve beside it.
                    session = Session.from_dict(internalize(loads(raw), args.file))
                    source_sha = digest(raw)
                if args.project:
                    session.workspace = resolved_workspace(args.project)
                session = imported_snapshot(session, args.file, source_sha)
                session = engine.store.remember(session, imported=True)
                if not args.dry_run:
                    archive = engine.archive_path(session)
                    if archive.is_file():
                        existing = Session.from_dict(read_archive(archive))
                        if existing.revision != session.revision:
                            raise SyncError("archive identity mismatch: " + str(archive))
                    else:
                        data, blobs = archive_bytes(session)
                        for name, blob in blobs.items():
                            write_blob(blob_dir(archive) / name, blob)
                        atomic_write(archive, data)
                emit({"session": session.key, "dry_run": args.dry_run}, args)
            elif args.command in ("handoff", "open"):
                destination = args.to if args.command == "handoff" else args.harness
                if destination not in adapters:
                    raise SyncError("unknown destination: " + destination)
                if args.command == "handoff":
                    session = engine.select(args.session, args.project)
                    item = engine.handoff(session, destination, mode=args.mode, budget=args.budget, note=args.note, explicit=True)
                else:
                    session = newest_foreign(engine, args.project, destination)
                    item = engine.handoff(session, destination, budget=args.budget, explicit=True) if session else {
                        "command": [adapters[destination].installation.executable or destination], "workspace": resolved_workspace(args.project)}
                emit(item if args.json else ("Would prepare " if args.dry_run else "Prepared ") + destination + ":\n" + shell_command(item["command"]), args)
                launch = args.command == "open" or args.launch
                if launch and not args.dry_run and not args.json:
                    if not adapters[destination].installation.executable:
                        raise SyncError("destination executable is not installed: " + destination)
                    # The harness runs after the lock is released so its own hooks can sync.
                    pending_launch = (item["command"], item["workspace"] or None)
                    if item.get("id") and item.get("workspace"):
                        # Its start hook must not inject another conversation (see launched_transfer).
                        engine.store.db.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", ("launching:" + destination,
                                                json.dumps([item["id"], normalized_workspace(item["workspace"]), time.time()])))
                        engine.store.db.commit()
            elif args.command == "sync":
                if args.to_claude and args.to_codex:
                    raise SyncError("choose only one of --to-claude and --to-codex")
                source = "codex" if args.to_claude else "claude" if args.to_codex else args.source
                destination = "claude" if args.to_claude else "codex" if args.to_codex else args.destination
                if args.session:
                    session = engine.select(args.session, args.project)
                    if source and source not in (session.harness, session.endpoint):
                        raise SyncError("session does not belong to selected source")
                    targets = [destination] if destination else [name for name, a in adapters.items() if a.installation.executable and name != session.endpoint]
                    results = [engine.handoff(session, target, budget=args.budget, explicit=True) for target in targets]
                else:
                    # A hook's request names its session: sync that session's own workspace.
                    project, fresh = resolve_request(engine, {"project": args.project, "hook": args.for_hook}) \
                        if args.for_hook else (args.project, None)
                    # A queued sync with no project of its own only takes the queue.
                    drain_only = args.queued and not args.project and not args.for_hook
                    results = [] if drain_only else engine.sync(source, destination, project, args.days, args.budget, fresh=fresh)
                    if not args.dry_run:
                        results += drain_pending(engine, directory, args)[0]
                emit({"transfers": results, "errors": engine.errors, "dry_run": args.dry_run} if args.json else
                     "{}{} handoff(s) across detected harnesses{}".format("Would prepare " if args.dry_run else "Prepared ", len(results), " ({} errors)".format(len(engine.errors)) if engine.errors else ""), args)
                if args.verbose and not args.json:
                    for item in results:
                        print("{} -> {} ({})".format(item["source_key"], item["destination"], item["mode"]), file=sys.stderr)
                if not args.dry_run:
                    trim_logs(directory)
                finish = auto_prune(engine, directory, config, args)
                if finish is not None:
                    args.after_release.append(finish)
            elif args.command == "prune":
                days = args.keep_days if args.keep_days is not None else (retention_from(config) or DEFAULT_RETENTION_DAYS)
                delete, copies = codex_delete(engine.adapters), []
                report = prune(engine.store, directory, days, args.dry_run, native=native_from(config), delete=delete,
                               codex_copies=copies)
                if not args.dry_run:
                    mark_pruned(engine.store)
                    trim_logs(directory)
                text = ""
                if args.compact_store:
                    # Runs under the sync lock taken above, so no scheduled sync writes meanwhile.
                    report.update(compact_archives(directory, args.dry_run))
                    report.update(engine.store.compact())
                    text += "\n{}{} archive(s) to the current format ({:.1f} MB -> {:.1f} MB); {} {} index row(s); index {:.1f} MB -> {:.1f} MB".format(
                        "Would convert " if args.dry_run else "Converted ", report["archives_converted"],
                        report["archive_bytes_before"] / 1e6, report["archive_bytes_after"] / 1e6,
                        "would compress" if args.dry_run else "compressed", report["index_rows_compressed"],
                        report["index_bytes_before"] / 1e6, report["index_bytes_after"] / 1e6)

                def finish_prune():
                    delete_codex_copies(directory, copies, delete, report)
                    summary = ("{}{} handoff folder(s), {} archive snapshot(s), {} image blob(s), {} superseded import(s), "
                               "{} plain duplicate(s) of compressed Codex imports and {} index row(s) of deleted transcripts, "
                               "{:.1f} MB (kept {} live transfers, retention {} days)").format(
                        "Would remove " if args.dry_run else "Removed ", report["handoffs_removed"], report["archives_removed"],
                        report["blobs_removed"], report["native_copies_removed"], report["compressed_duplicates_removed"],
                        report["index_rows_forgotten"], report["bytes_freed"] / 1e6, report["kept_transfers"], days)
                    emit(report if args.json else summary + text, args)
                args.after_release.append(finish_prune)
            if not args.json:
                report_errors(engine, args)
            status = 1 if engine.errors else 0
        finally:
            engine.close()
    return status, pending_launch


# Everything install.py writes, and what Python adds.
INSTALLED_FILES = {"agent_session_sync", "agent-session-sync.py", "memory-sync.py", "install.py", "pyproject.toml",
                   "README.md", "LICENSE", "__pycache__", releases.PINNED}


def managed_prefix():
    """The --prefix this copy was installed with, or None when the installer did not make it.

    The installer deletes the PREFIX/current it replaces, so any other file there rules it out:
    a git checkout can also be in a directory named current."""
    root = Path(__file__).resolve().parents[1]
    try:
        if root.name == "current" and INSTALLED_FILES.issuperset(os.listdir(str(root))):
            return root.parent
    except OSError:
        pass
    return None


def update(args):
    """Run a release's published installer; it updates code and automation in place."""
    if args.memories:
        # The installer refreshes the automation already in place; it never adds any.
        raise SyncError("update keeps the automation already in place; enable the memory companion "
                        "with `agent-session-sync install --memories`")
    if args.check and args.ref:
        raise SyncError("--check looks up the newest release; it takes no --ref")
    if args.unsigned and not args.ref:
        raise SyncError("--unsigned needs --ref")
    if args.ref and not args.unsigned and not re.match(r"v\d", args.ref):
        raise SyncError("{} is not the tag of a release, so it is not signed; add --unsigned to install it all the same".format(args.ref))
    ref, prefix = args.ref, managed_prefix()
    if ref is None:
        version, ref = releases.latest()
        newer = releases.newer(version)
        if args.check:
            emit({"installed": __version__, "release": version, "update_available": newer} if args.json else
                 "agent-session-sync {} is installed; {}".format(__version__, "{} is available: run `agent-session-sync update`".format(version)
                                                                 if newer else "the newest release is " + version), args)
            return 0
        if not newer and releases.number(version) != releases.number(__version__):
            if prefix and not args.dry_run and releases.pinned(prefix):
                (prefix / "current" / releases.PINNED).unlink()
            message = "agent-session-sync {} is newer than the newest release, {}; nothing was installed. `--ref main --unsigned` installs the " \
                      "development version, `--ref {}` this release.".format(__version__, version, ref)
            emit({"ref": ref, "commit": None, "dry_run": args.dry_run, "status": 0, "output": [message]} if args.json else message, args)
            return 0
    # The installer gets a commit. This names what the user chose, for the note in the installed copy.
    environment = dict(os.environ, AGENT_SESSION_SYNC_PIN=args.ref or "")
    with releases.installer(ref, unsigned=args.unsigned) as (command, sha):
        if getattr(args, "state_dir", None):
            command += ["--state-dir", str(Path(args.state_dir).expanduser().absolute())]
        if prefix:
            command += ["--prefix", str(prefix)]
        if args.dry_run:
            command.append("--dry-run")
        if not (args.json or args.quiet):
            return subprocess.call(command, env=environment)
        # The installer always narrates; keep that out of machine-readable or quiet output.
        process = releases.captured(command, env=environment)
        if args.json:
            emit({"ref": ref, "commit": sha, "dry_run": args.dry_run, "status": process.returncode,
                  "output": process.stdout.splitlines()}, args)
        elif process.returncode:
            sys.stderr.write(process.stdout)
        return process.returncode


def broken_pipe():
    """The reader went away. Point stdout at devnull so the exit flush adds no noise."""
    try:
        descriptor = os.open(os.devnull, os.O_WRONLY)
        os.dup2(descriptor, sys.stdout.fileno())
        os.close(descriptor)
    except (OSError, ValueError, AttributeError):
        pass
    return 1


def main(argv=None):
    argv = legacy_arguments(list(sys.argv[1:] if argv is None else argv))
    try:
        args = parser().parse_args(argv)
    except UsageError as exc:
        message, usage = exc.args
        # Global options work on either side of the command, so look before any "--".
        if "--json" in (argv[:argv.index("--")] if "--" in argv else argv):
            write_output(json.dumps({"error": message, "usage": usage.strip()}))
        else:
            sys.stderr.write(usage + message + "\n")
        return 2
    for name, value in dict(dry_run=False, json=False, quiet=False, refresh=False, config=None, state_dir=None, verbose=False).items():
        if not hasattr(args, name):
            setattr(args, name, value)
    try:
        return execute(args)
    except BrokenPipeError:
        status = broken_pipe()
        return 0 if args.command == "hook" else status
    except Exception as exc:
        # Hooks must never block a turn or emit malformed protocol output.
        if args.command == "hook":
            print("{}")
            print("agent-session-sync hook: " + str(exc), file=sys.stderr)
            return 0
        if not isinstance(exc, (SyncError, OSError, ValueError, TypeError, sqlite3.Error, subprocess.SubprocessError)):
            raise
        if args.json:
            write_output(json.dumps({"error": str(exc)}))
        else:
            print("agent-session-sync: " + str(exc), file=sys.stderr)
        return 1
