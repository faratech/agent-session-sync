"""Archive format 3: inline images are stored once, beside the archives, and tool results once.

A conversation with screenshots repeats the same base64 images in every archive snapshot, and
base64 barely compresses. So each inline image of MIN_BLOB_CHARS or more goes into
archives/blobs/<sha256>.<ext> (the decoded image, so it opens as an ordinary file), and the
blob's path, relative to the archive file, takes its place. An image is a string
`data:image/...;base64,...` or the data of a source {"type": "base64", "media_type": "image/..."}.

The text of a tool result is mostly a copy of the result itself, which is kept in the event's
data. Where output_text() rebuilds exactly that text, the event has "text_from" instead:

    {"archive_version": 3,
     "blobs": [{"path": ["events", 3, "data", "output", 1, "image_url"],
                "file": "../blobs/<sha256>.png", "prefix": "data:image/png;base64,",
                "sha256": "<sha256>"}],
     "events": [..., {"data": {"output": "..."}, "text_from": "data.output", ...}],
     ... the other version 1 portable session fields ...}

Only the listed paths are references, so no conversation text is ever mistaken for one. An
archive with nothing to move or leave out is written exactly as version 1. Version 2 (2.2.0
to 2.4.0) has only the data:image/ blobs. Every reader goes through internalize(), which
restores the original session; a missing or changed blob is an error, never a silent loss.

"archive_version" and then "blobs" (empty or not) open the file: releases that do not know a
version refuse the archive by the first, and prune keeps its images by the second.
"""
import base64
import binascii
import hashlib
import itertools
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .io import Streamed, SyncError, atomic_write, json_bytes, loads, serializing, session_json
from .model import Session, event_fields

ARCHIVE_VERSION = 3
MIN_BLOB_CHARS = 64 * 1024
BLOB_DIR = "blobs"
REFERENCE = re.compile(r"\.\./" + BLOB_DIR + r"/([a-f0-9]{64})\.([a-z0-9]{1,10})")
PREFIX = re.compile(r"data:image/[A-Za-z0-9.+-]+(?:;[^,;]*)*;base64,")
EXTENSIONS = {"image/jpeg": "jpg", "image/svg+xml": "svg", "image/x-icon": "ico", "image/vnd.microsoft.icon": "ico"}
IMAGE = re.compile(r"image/[A-Za-z0-9.+-]+")
# Where an archived event whose text was left out has it (see output_text).
TEXT_FROM = "data.output"
# A shorter text takes no more room than saying where it is.
MIN_TEXT_CHARS = 64
# json_bytes sorts keys, so an archive of version 2 or later begins with this key.
VERSION_HEAD = re.compile(rb'\{\s*"archive_version"\s*:\s*(\d*)')


class UnsupportedArchive(SyncError):
    """An archive of a version this release does not know: intact, but only a newer release can read it."""


@dataclass(frozen=True)
class Blob:
    """Content-addressed bytes: an existing file of the same size is the same blob. Decoded from
    the session's own string only when needed, so a session's images are not all held twice."""
    source: str
    start: int
    size: int

    @property
    def data(self):
        return base64.b64decode(self.source[self.start:])


def write_blob(path, blob):
    path = Path(path)
    try:
        if path.stat().st_size == blob.size:
            return
    except OSError:
        pass
    # A blob of the wrong size is garbage under its own content address.
    atomic_write(path, blob.data, replace=True)


def _extension(media):
    if media in EXTENSIONS:
        return EXTENSIONS[media]
    subtype = re.sub(r"[^a-z0-9]", "", media.split("/", 1)[1])[:10]
    return subtype or "img"


def output_text(value, depth=16):
    """The text of a tool result, from its data.output. This is a fixed part of archive format 3:
    archives rely on it, so it does not follow later changes of adapters.text."""
    if isinstance(value, str):
        return value
    if not depth:
        return ""
    if isinstance(value, (list, tuple)):
        return "\n".join(part for part in (output_text(item, depth - 1) for item in value if isinstance(item, (str, dict))) if part)
    if isinstance(value, dict):
        if value.get("type", value.get("kind")) in ("text", "input_text", "output_text"):
            found = value.get("text")
            return found if isinstance(found, str) else ""
        return output_text(value.get("content"), depth - 1)
    return ""


@serializing()
def archive_bytes(session):
    """The archive file for a session (Streamed) and the blobs it references ({file name: Blob})."""
    entries, blobs, moved, implied = [], {}, {}, set()

    def move(value, path, media):
        match = PREFIX.match(value, 0, 512)
        if match:
            media = match.group(0)[5:].split(";", 1)[0]
        elif not isinstance(media, str) or not IMAGE.fullmatch(media):
            return value
        start = match.end() if match else 0
        payload = value[start:]
        try:
            raw = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError):
            return value
        # Only a payload that re-encodes to the same text can be restored byte for byte.
        if base64.b64encode(raw).decode("ascii") != payload:
            return value
        sha = hashlib.sha256(raw).hexdigest()
        name = "{}.{}".format(sha, _extension(media.lower()))
        reference = "../{}/{}".format(BLOB_DIR, name)
        blobs[name] = Blob(value, start, len(raw))
        entries.append({"path": path, "file": reference, "prefix": value[:start], "sha256": sha})
        return reference

    def walk(value, path, media=None):
        if isinstance(value, str):
            return value if len(value) < MIN_BLOB_CHARS else move(value, path, media)
        if isinstance(value, (list, tuple)):
            return [walk(item, path + [index]) for index, item in enumerate(value)]
        if isinstance(value, dict):
            source = value.get("media_type") if value.get("type") == "base64" else None
            return {key: walk(item, path + [key], source if key == "data" else None) for key, item in value.items()}
        return value

    def stored(index, event):
        """An event as the archive holds it. Only one with an image is kept (in moved); the others are
        made again when they are written, so a long conversation is not held twice."""
        if index in moved:
            return moved[index]
        value = event_fields(event)
        if index in implied:
            del value["text"]
            value["text_from"] = TEXT_FROM
        return value

    for index, event in enumerate(session.events):
        if event.kind == "tool_result" and len(event.text) >= MIN_TEXT_CHARS and output_text(event.data.get("output")) == event.text:
            implied.add(index)
        found = len(entries)
        value = walk(stored(index, event), ["events", index])
        if len(entries) > found:
            moved[index] = value
    head = walk(session.head(), [])
    if entries or implied:
        head.update(archive_version=ARCHIVE_VERSION, blobs=entries)
    json_bytes(head)  # what cannot be serialized is refused here, before any file is written
    return Streamed(lambda: session_json(head, map(stored, itertools.count(), session.events))), blobs


def blob_dir(archive):
    """Where an archive's blobs live: archives/blobs beside archives/<conversation>/."""
    return Path(archive).parent.parent / BLOB_DIR


def references(document):
    """Blob file names a parsed archive document references (none for version 1)."""
    if not isinstance(document, dict) or "archive_version" not in document:
        return set()
    names = set()
    for entry in document.get("blobs") or ():
        match = REFERENCE.fullmatch(entry.get("file", "")) if isinstance(entry, dict) and isinstance(entry.get("file"), str) else None
        if match:
            names.add(match.group(1) + "." + match.group(2))
    return names


BLOBS_KEY = b'\n  "blobs": '


def references_from_file(path, chunk=65536):
    """Blob file names an archive file references, read from its head.

    json_bytes sorts keys and indents by two, so an archive of version 2 or 3 written here
    opens with "archive_version" and then the "blobs" list, before any event: prune reads
    only that list instead of the whole archive. Other layouts are parsed in full. A version
    this release does not know might name its blobs in another way: ValueError.
    """
    with open(str(path), "rb") as stream:
        data = stream.read(chunk)
        version = version_of(data)
        if version == 1:
            return set()
        if version not in (2, ARCHIVE_VERSION):
            raise ValueError("unsupported archive version: {}".format(path))
        start = data.find(BLOBS_KEY, 0, 512)
        if start < 0:
            return references(loads(data + stream.read()))
        decoder = json.JSONDecoder()
        while True:
            # A multibyte character cut at the end of the buffer only shortens the tail.
            text = data[start + len(BLOBS_KEY):].decode("utf-8", errors="ignore")
            try:
                entries = decoder.raw_decode(text)[0]
                break
            except ValueError:
                more = stream.read(len(data))
                if not more:
                    raise ValueError("archive ends inside its blob list: {}".format(path))
                data += more
    return references({"archive_version": ARCHIVE_VERSION, "blobs": entries})


def internalize(document, archive, blobs=None):
    """Restore a parsed archive document of version 2 or 3 to the version 1 session it was written from.

    The document is changed in place. Version 1 documents are returned unchanged. blobs are those
    archive_bytes gave for the same session: their files need not be there.
    """
    if not isinstance(document, dict) or "archive_version" not in document:
        return document
    version = document.pop("archive_version")
    if type(version) is not int or version not in (2, ARCHIVE_VERSION):
        raise UnsupportedArchive("unsupported archive version: {!r}; update agent-session-sync to read {}".format(version, archive))
    entries = document.pop("blobs", None)
    if not isinstance(entries, list):
        raise SyncError("archive blob list is invalid: {}".format(archive))
    base = Path(archive).parent
    cache = {"../{}/{}".format(BLOB_DIR, name): blob.source[blob.start:] for name, blob in (blobs or {}).items()}
    for entry in entries:
        if not isinstance(entry, dict):
            raise SyncError("archive blob entry is invalid: {}".format(archive))
        path, reference, prefix, sha = (entry.get(k) for k in ("path", "file", "prefix", "sha256"))
        match = REFERENCE.fullmatch(reference) if isinstance(reference, str) else None
        if (not match or match.group(1) != sha or not isinstance(prefix, str)
                or not (PREFIX.fullmatch(prefix) or version == ARCHIVE_VERSION and not prefix) or not isinstance(path, list) or not path or any(type(p) not in (str, int) for p in path)):
            raise SyncError("archive blob entry is invalid: {}".format(archive))
        parent = document
        try:
            for step in path[:-1]:
                parent = parent[step]
            current = parent[path[-1]]
        except (KeyError, IndexError, TypeError):
            raise SyncError("archive blob reference points nowhere: {}".format(archive))
        if current != reference:
            raise SyncError("archive blob reference does not match its entry: {}".format(archive))
        if reference not in cache:
            location = base / reference
            try:
                raw = location.read_bytes()
            except OSError as exc:
                raise SyncError("archive blob missing: {} ({})".format(os.path.normpath(str(location)), exc))
            if hashlib.sha256(raw).hexdigest() != sha:
                raise SyncError("archive blob is corrupt: {}".format(os.path.normpath(str(location))))
            cache[reference] = base64.b64encode(raw).decode("ascii")
        parent[path[-1]] = prefix + cache[reference]
    events = document.get("events")
    for event in events if version == ARCHIVE_VERSION and isinstance(events, list) else ():
        if isinstance(event, dict) and "text_from" in event:
            data = event.get("data")
            if event.pop("text_from") != TEXT_FROM or "text" in event or not isinstance(data, dict) or "output" not in data:
                raise SyncError("archive text reference is invalid: {}".format(archive))
            event["text"] = output_text(data["output"])
    return document


def read_archive(path, blobs=None):
    """The version 1 session document stored in an archive file of any version (blobs: see internalize)."""
    return internalize(loads(Path(path).read_bytes()), path, blobs)


def version_of(data):
    """The version of an archive written by this module, from its first bytes (0: not a number)."""
    match = VERSION_HEAD.match(data)
    return int(match.group(1) or 0) if match else 1


def portable(session):
    """The version 1 bytes of a session, in pieces."""
    return session_json(session.head(), map(event_fields, session.events))


def compact_archives(directory, dry_run=False):
    """Convert archives of versions 1 and 2 that version 3 makes smaller, in place.

    Each conversion is verified to restore the same session before the file is
    replaced, and the file keeps its modification time, which prune relies on.
    """
    archives = Path(directory) / "archives"
    report = {"archives_converted": 0, "archive_bytes_before": 0, "archive_bytes_after": 0, "blobs_written": 0}
    if not archives.is_dir():
        return report
    for conversation in sorted(archives.iterdir()):
        if conversation.name == BLOB_DIR or not conversation.is_dir():
            continue
        for snapshot in sorted(conversation.glob("*.json")):
            if not snapshot.is_file():
                continue
            with snapshot.open("rb") as stream:
                if version_of(stream.read(64)) not in (1, 2):
                    continue
            try:
                original = Session.from_dict(read_archive(snapshot))
            except (SyncError, ValueError):
                continue
            content, blobs = archive_bytes(original)
            data = b"".join(content)
            if version_of(data) == 1:
                continue
            folder = blob_dir(snapshot)
            stat = snapshot.stat()
            if not dry_run:
                for name, blob in blobs.items():
                    if not (folder / name).is_file():
                        report["blobs_written"] += 1
                    write_blob(folder / name, blob)
                restored = Session.from_dict(internalize(loads(data), snapshot))
                if any(old != new for old, new in itertools.zip_longest(portable(original), portable(restored))):
                    raise SyncError("archive conversion does not restore the original: {}".format(snapshot))
                atomic_write(snapshot, data, replace=True)
                os.utime(str(snapshot), ns=(stat.st_atime_ns, stat.st_mtime_ns))
            report["archives_converted"] += 1
            report["archive_bytes_before"] += stat.st_size
            report["archive_bytes_after"] += len(data)
    return report
