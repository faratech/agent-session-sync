"""One-time removal of imports made from conversations that automatic sync leaves out now.

Releases before 2.3.0 also imported Claude sessions that a program had started and nobody typed in, and
conversations of Antigravity subagents. Those imports stay in the history of Codex and Claude, where
prune keeps the newest one of each conversation.

A copy goes only when its source is still on disk, reads without a gap and is left out, nothing the
user typed was imported either, the user did not ask for it (handoff, or sync --session), its bytes are
what sync wrote, and nothing shows that it was used. This runs without the sync lock, so sessions that
start meanwhile are not held up: the ledger is only read, and every check is repeated right before each
removal. What an interrupted run leaves, the next finds.
"""
import contextlib
import functools
import json
import mmap
import os
import re
import sqlite3
import time
from pathlib import Path

from .adapters import HOST_STARTED, INTERRUPTED, WORKSPACE_UNKNOWN, Antigravity, Claude
from .blobs import read_archive
from .io import SyncError
from .prune import SETTLE_SECONDS, settled_copy, unlink
from .store import located

# The transcript of a session a host program started has one of these. A large one without them is a
# conversation, and need not be parsed to know that.
HOST_MARK = re.compile(rb'"(?:unclassified|host_synthetic)"')
RENAMED = re.compile(rb'"custom-title"')
SMALL = 1 << 20
# The first renderer version whose transfers say whether the user asked for them (release 2.2.0).
MARKS_EXPLICIT = 4


def signature(path):
    stat = os.stat(str(path))
    return stat.st_mtime_ns, stat.st_size


def squeezed(text):
    """Text without its white space: how messages are joined has changed between releases."""
    return "".join(text.split())


def left_out(adapter, ref):
    """(why automatic sync leaves this conversation out, its title, its messages), or None when it does not."""
    size = os.stat(ref.path).st_size
    if isinstance(adapter, Claude) and size:
        with open(ref.path, "rb") as stream, contextlib.closing(mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ)) as content:
            if size > SMALL and not HOST_MARK.search(content) or RENAMED.search(content):
                return None
    session = adapter.read(ref)
    # Only a conversation with messages was ever imported. A source with an issue may have lost some, and
    # so may one without any, unless it was a program's: a run that only reports an error has none now.
    if (any(event.kind in ("user", "attachment") for event in session.events) or not session.events and HOST_STARTED not in session.issues
            or not {HOST_STARTED, WORKSPACE_UNKNOWN}.issuperset(session.issues)):
        return None
    # Without a prompt the title is only the id; its first words tell more.
    title = next((event.text for event in session.events if event.text.strip()), "")
    if not isinstance(adapter, Antigravity) and HOST_STARTED not in session.issues:
        return None
    return ("Antigravity subagent" if isinstance(adapter, Antigravity) else "started by a program", title,
            {squeezed(event.text) for event in session.events})


def noise(item, source):
    """The import's title when all of it is noise: nothing in it was typed by the user, though the source
    may not show that now, and the source still has the rest. None otherwise, or when it cannot be told."""
    try:
        events = read_archive(Path(item["archive"]))["events"]
        if not events or any(event["kind"] in ("user", "attachment") and event["text"] not in INTERRUPTED for event in events):
            return None
        lost = [event["text"] for event in events if event["text"] not in INTERRUPTED and squeezed(event["text"]) not in source[4]]
        if lost:  # unless this release only no longer reads it as a message, as an error of the API
            content = Path(source[2]).read_bytes()
            if not all(json.dumps(text.strip(), ensure_ascii=False)[1:-1].encode("utf-8") in content for text in lost):
                return None
        return source[1] or next((event["text"] for event in events if event["text"].strip()), item["source_key"])
    except (OSError, SyncError, ValueError, KeyError, TypeError, AttributeError):
        return None


def sources_left_out(adapters, keys):
    """Source key: (why it is left out, title, transcript, its signature, messages), for these source keys. One
    that is gone or cannot be read, or that has two transcripts, is not among them."""
    found = {}
    for adapter in adapters.values():
        if isinstance(adapter, Antigravity):
            subagents = adapter.subagents()
            refs = [ref for ref in adapter.conversations() if ref.native_id in subagents]
        elif isinstance(adapter, Claude):
            refs = list(adapter.discover())
        else:
            continue
        for ref in refs:
            key = "{}:{}:{}".format(adapter.installation.harness, adapter.installation.profile, ref.native_id)
            if key not in keys:
                continue
            if key in found:
                found[key] = None
                continue
            try:
                before = signature(ref.path)
                why = left_out(adapter, ref)
            except (SyncError, OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
                why = None
            found[key] = why and why[:2] + (ref.path, before, why[2])
    return {key: value for key, value in found.items() if value}


def ledger(directory, transfer_id=None):
    """Finished and unfinished native imports in the index, read without the sync lock."""
    directory = Path(directory).absolute()
    if not (directory / "sessions.sqlite3").is_file():
        return
    with contextlib.closing(sqlite3.connect((directory / "sessions.sqlite3").as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        rows = db.execute("SELECT source_key, destination, document FROM transfers" + (" WHERE id=?" if transfer_id else ""),
                          (transfer_id,) if transfer_id else ()).fetchall()
    for source_key, destination, document in rows:
        try:
            item = json.loads(document)
        except ValueError:
            continue
        if isinstance(item, dict) and all(isinstance(item.get(k), str) and item[k] for k in ("id", "target", "native_id")):
            yield dict(located(item, str(directory) + os.sep), source_key=source_key, destination=destination)


def automatic(item):
    version = item.get("renderer_version")
    return (item.get("state") == "complete" and bool(item.get("target_sha")) and not item.get("explicit") and not item.get("note")
            and isinstance(version, int) and version >= MARKS_EXPLICIT)


def candidates(directory, adapters, settle, harnesses=("claude", "codex")):
    """(import, why its source is left out, the copy or None when it is in use, recent or changed)."""
    imports = list(ledger(directory))
    sources = sources_left_out(adapters, {item["source_key"] for item in imports if automatic(item)})
    protected = {os.path.normpath(item["target"]) for item in imports if not automatic(item) or item["source_key"] not in sources}
    for item in imports:
        target = os.path.normpath(item["target"])
        harness = item["destination"].split("@", 1)[0]
        if target in protected or harness not in harnesses or item["destination"] not in adapters:
            continue
        protected.add(target)  # once, however many transfers name it
        if Path(target).is_file() or Path(target + ".zst").is_file():
            source = sources[item["source_key"]]
            title = noise(item, source)
            yield item, (source[0], title or source[1]) + source[2:], None if title is None else settled_copy(item, harness, settle)


def unchanged_since(directory, item, source, copy, settle):
    """Whether everything candidates() found still holds."""
    try:
        if signature(source[2]) != source[3]:
            return False
        again = settled_copy(item, item["destination"].split("@", 1)[0], settle)
        if again is None or signature(copy[2]) != (copy[1].st_mtime_ns, copy[1].st_size) or again[2] != copy[2]:
            return False
        return all(automatic(row) for row in ledger(directory, item["id"]))
    except (OSError, SyncError, sqlite3.Error):
        return False


def clean(directory, adapters, delete, dry_run=False, now=None, tell=None, harnesses=("claude", "codex")):
    """Remove those copies, Codex ones with delete (see cli.codex_delete), and report each one.
    harnesses: the destinations prune may remove copies from (see prune.native_from).
    tell(entry): called for every copy as it is removed, or found by a dry run."""
    settle = (time.time() if now is None else now) - SETTLE_SECONDS
    report = {"dry_run": dry_run, "removed": [], "kept": [], "bytes_freed": 0}
    for item, source, copy in list(candidates(directory, adapters, settle, harnesses)):
        path, codex = Path(item["target"]), item["destination"].split("@", 1)[0] == "codex"
        entry = {"destination": item["destination"], "native_id": item["native_id"], "path": str(path), "source": item["source_key"],
                 "reason": source[0], "title": source[1]}
        gone, still = False, functools.partial(unchanged_since, directory, item, source, copy, settle)
        if copy is not None:
            entry.update(path=str(copy[2]), bytes=copy[1].st_size)
            if dry_run:
                gone = not codex or delete(item["destination"], item["native_id"], path, check=True)
            elif still():
                gone = (delete(item["destination"], item["native_id"], path, still=still) if codex else unlink(path)) \
                    and not path.exists() and not Path(str(path) + ".zst").exists()
        report["removed" if gone else "kept"].append(entry)
        if gone:
            report["bytes_freed"] += entry["bytes"]
            if tell:
                tell(entry)
    return report
