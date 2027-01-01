"""Strict transcript reading and private, atomic artifact writes."""
import codecs
import contextlib
import hashlib
import json
import os
import re
import shutil
import tempfile
import sys
import ntpath
from contextlib import closing
from dataclasses import dataclass
from io import BufferedReader
from pathlib import Path
from urllib.parse import unquote, urlsplit


class SyncError(Exception):
    pass


class TranscriptTooLarge(SyncError):
    pass


# The records kept of one conversation, as they stand in its files, and the size of one file (decoded).
# Only an adapter that leaves records out reads a file larger than what it may keep. Raise PARSER_VERSION
# along with these: transcripts that were refused for them are remembered by it (see Engine.scan).
MAX_TRANSCRIPT_BYTES = 256 << 20
MAX_FILE_BYTES = 2 << 30
BLOCK = 1 << 20
# The first records of a transcript are kept whether parse() uses them or not: it looks for the mark of a
# version 1 import only there, and tells a transcript without a record it needs from an empty one.
LEADING = 5
# Names of files atomic_write has not finished; prune removes the ones a killed process left.
TEMPORARY_PREFIX = ".session-sync-"
SURROGATE_ESCAPE = re.compile(r"\\u[dD][89a-fA-F]")
LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def scrub(value):
    """Replace lone UTF-16 surrogates, which JSON permits but UTF-8 cannot encode."""
    if isinstance(value, str):
        return LONE_SURROGATE.sub("\ufffd", value)
    if isinstance(value, list):
        return [scrub(item) for item in value]
    if isinstance(value, dict):
        return {scrub(key): scrub(item) for key, item in value.items()}
    return value


def loads(data, strict=False):
    """json.loads that only pays for surrogate scrubbing when an escape could produce one.

    strict: data is text strictly decoded from UTF-8, so it holds no surrogate itself. Searching a
    transcript for one takes more than half as long as parsing it.
    """
    if isinstance(data, (bytes, bytearray)):
        encoding = json.detect_encoding(data)
        try:
            data, strict = bytes(data).decode(encoding), True
        except UnicodeDecodeError:
            # As json.loads does: detect UTF-8/16/32, keeping raw surrogates for scrubbing.
            data = bytes(data).decode(encoding, "surrogatepass")
    try:
        value = json.loads(data)
        return scrub(value) if SURROGATE_ESCAPE.search(data) or not strict and LONE_SURROGATE.search(data) else value
    except RecursionError:
        # Pathologically nested input is malformed data, not an interpreter failure.
        raise json.JSONDecodeError("JSON nesting is too deep", data, 0)
    except json.JSONDecodeError:
        raise
    except ValueError as exc:
        # json reports an integer literal over the digit limit as a plain ValueError.
        raise json.JSONDecodeError(str(exc), data, 0)


def workspace_path(value, windows=None):
    """Convert a file URI to a filesystem spelling without accessing it."""
    if not isinstance(value, str):
        raise SyncError("workspace must be a path string")
    if not value.lower().startswith("file:"):
        return value
    windows = os.name == "nt" if windows is None else windows
    try:
        uri = urlsplit(value)
    except ValueError as exc:
        raise SyncError("invalid file URI: {}".format(exc))
    if uri.query or uri.fragment or uri.username is not None or uri.password is not None:
        raise SyncError("file workspace URI cannot contain credentials, query, or fragment")
    host, path = unquote(uri.netloc), unquote(uri.path)
    if host and host.lower() != "localhost":
        if windows and len(host) == 2 and host[0].isalpha() and host[1] == ":":
            path = host + path
        elif windows:
            if ":" in host or "/" in host or "\\" in host:
                raise SyncError("invalid UNC workspace host")
            path = "//" + host + path
        else:
            raise SyncError("nonlocal file URI requires a mounted local path or --project mapping")
    if windows and len(path) >= 3 and path[0] == "/" and path[1].isalpha() and path[2] == ":":
        path = path[1:]
    if not path:
        raise SyncError("file workspace URI has no path")
    return path


def resolved_workspace(value):
    if not value:
        return ""
    path = workspace_path(value)
    # Resolving a UNC comparison must not probe or authenticate to a server.
    if os.name == "nt" and path.startswith(("\\\\", "//")):
        return ntpath.normpath(path)
    try:
        resolved = str(Path(path).expanduser().resolve())
    except (OSError, RuntimeError, ValueError) as exc:
        if getattr(exc, "winerror", None) != 123:
            raise SyncError("cannot resolve workspace: {}".format(exc))
        # Not a legal Windows name, such as an external adapter's remote://1. Only Python 3.8 refuses it.
        resolved = os.path.realpath(path)
    try:
        resolved.encode("utf-8")
    except UnicodeEncodeError:
        # POSIX names with undecodable bytes cannot be stored in the UTF-8 portable format.
        raise SyncError("workspace path is not valid UTF-8: {!r}".format(resolved))
    return resolved


def normalized_workspace(value):
    return os.path.normcase(resolved_workspace(value))


def write_output(value, end="\n"):
    """CLI/protocol output is UTF-8 even when a Windows pipe uses an ACP locale."""
    data = value + end
    binary = getattr(sys.stdout, "buffer", None)
    if binary is not None:
        binary.write(data.encode("utf-8"))
        binary.flush()
    else:
        sys.stdout.write(data)


def digest(data):
    return hashlib.sha256(data).hexdigest()


JSON = json.JSONEncoder(ensure_ascii=False, sort_keys=True, indent=2)


@contextlib.contextmanager
def serializing():
    try:
        yield
    except UnicodeEncodeError as exc:
        raise SyncError("value is not valid Unicode (lone surrogate): {}".format(exc))
    except RecursionError:
        raise SyncError("value is nested too deeply to serialize")


def json_bytes(value):
    with serializing():
        return (JSON.encode(value) + "\n").encode("utf-8")


def session_json(document, events):
    """json_bytes(dict(document, events=list(events))) in pieces, encoding one event at a time."""
    with serializing():
        # An encoded string holds no raw line break, so only a top-level key follows one and two
        # spaces, and an event encoded by itself needs nothing but its indentation.
        head, tail = JSON.encode(dict(document, events=[])).split('\n  "events": []')

        def text():
            yield head + '\n  "events": ['
            separator = "\n    "
            for event in events:
                yield separator + JSON.encode(event).replace("\n", "\n    ")
                separator = ",\n    "
            yield ("]" if separator == "\n    " else "\n  ]") + tail + "\n"
        yield from utf8_pieces(text())


def utf8_pieces(strings, size=1 << 20):
    """The strings joined and encoded, in pieces of at least size characters (the last can be shorter)."""
    held, length = [], 0
    for value in strings:
        held.append(value)
        length += len(value)
        if length >= size:
            yield "".join(held).encode("utf-8")
            held, length = [], 0
    yield "".join(held).encode("utf-8")


def file_pieces(path, size=1 << 20):
    with open(str(path), "rb") as stream:
        yield from iter(lambda: stream.read(size), b"")


def file_sha(path):
    value = hashlib.sha256()
    for piece in file_pieces(path):
        value.update(piece)
    return value.hexdigest()


def file_state(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


class Streamed:
    """The content of a file, made in pieces each time it is needed: a long conversation's archive
    is never in memory as a whole. pieces() returns the same bytes every time; their digest and
    size are known once all were made."""

    def __init__(self, pieces):
        self.pieces, self.sha, self.size, self.verified = pieces, None, None, None

    def __iter__(self):
        value, size = hashlib.sha256(), 0
        for piece in self.pieces():
            value.update(piece)
            size += len(piece)
            yield piece
        self.sha, self.size = value.hexdigest(), size

    def matches(self, path):
        """Whether the file at path holds exactly this. One that was found to, or was written with it,
        is not read again while its size and time stay the same: a sync asks for every destination."""
        state = file_state(os.stat(str(path)))
        if state == self.verified:
            return True
        if self.sha is None:
            with open(str(path), "rb") as stream:
                same = all(stream.read(len(piece)) == piece for piece in self) and not stream.read(1)
        else:
            same = state[2] == self.size and file_sha(path) == self.sha
        if same:
            self.verified = state
        return same


def streamed(data):
    return data if isinstance(data, Streamed) else Streamed(lambda: (data,))


@dataclass(frozen=True)
class SharedArtifact:
    source: Path
    data: Streamed


def atomic_share(source, path, data):
    """Link immutable content, falling back to an exclusively created copy."""
    source, path, data = Path(source), Path(path), streamed(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.is_file() and data.matches(path):
            return
        raise SyncError("refusing to overwrite unfamiliar shared artifact: {}".format(path))
    if not data.matches(source):
        raise SyncError("shared artifact source changed: {}".format(source))
    try:
        os.link(source.resolve(), path)
    except FileExistsError:
        raise SyncError("shared artifact destination appeared during commit: {}".format(path))
    except OSError:
        atomic_write(path, data)


def exclusive_copy(path, pieces):
    try:
        descriptor = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    except FileExistsError:
        raise SyncError("destination appeared during commit: {}".format(path))
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.writelines(pieces)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        # A partial copy must not be mistaken for a complete artifact.
        try:
            os.unlink(str(path))
        except OSError:
            pass
        raise


class Room:
    """What may be kept of one conversation's records, across all the files it is read from."""

    def __init__(self, limit=None):
        self.limit, self.kept = MAX_TRANSCRIPT_BYTES if limit is None else limit, 0

    def add(self, size, path):
        self.kept += size
        if self.kept > self.limit:
            raise transcript_too_large(path, self.limit)


def content_blocks(path, stream, size=None):
    """The content of an open transcript, decompressed for a .zst, block by block: all, or its first size bytes."""
    with closing(zstd_blocks(path, stream) if str(path).lower().endswith(".zst") else plain_blocks(stream)) as blocks:
        for block in blocks:
            if size is not None:
                block = block[:size]
                size -= len(block)
            yield block
            if size == 0:
                return


def plain_blocks(stream):
    yield from iter(lambda: stream.read(BLOCK), b"")


def split_lines(blocks, path, limit):
    """(line without its LF, whether it is what follows the last LF) for each line of content read in
    blocks. JSON permits U+0085/U+2028/U+2029 inside strings; only LF (with optional CR) delimits
    JSONL records, and it never occurs inside a multibyte UTF-8 sequence."""
    parts, size = [], 0  # of a line that is not complete yet
    for block in blocks:
        first, *rest = block.split(b"\n")
        parts.append(first)
        size += len(first)
        if size > limit:
            raise transcript_too_large(path, limit)
        if rest:
            yield b"".join(parts), False
            parts = [rest.pop()]
            size = len(parts[0])
            for line in rest:
                yield line, False
    yield b"".join(parts), True


def nobody_uses(line, unused):
    """Whether a JSONL line (bytes) starts as a record that parse() never reads and holds none that it does.
    See Adapter.unused; no when in doubt."""
    start = unused[0].match(line)
    return start is not None and unused[1].search(line, start.end()) is None


def whole(line):
    """Whether a JSONL line (bytes) that nobody_uses is just one complete record, told without decoding it.

    Complete records joined on the line show as }{" or by the NULs between them; valid JSON holds neither.
    A record that was cut off misses closing braces, alone or before another one. The counts agree then
    only if its text holds as many extra ones by chance. That is missed, as are records joined by a space or
    a comma, but only the note about it is lost: nothing on the line is used.
    """
    return line.endswith((b"}", b"}\r")) and line.count(b"{") == line.count(b"}") and b'}{"' not in line and b"\0" not in line


def decode_line(path, number, chunk, last):
    """(records on a JSONL line, JSON error of a record cut short at its end or None, issues). Raises
    for any other content, except in the last line: that one can still be being written."""
    bad, notes = None, []
    try:
        line = chunk.decode("utf-8")
    except UnicodeDecodeError as exc:
        # A record cut short or torn inside a multibyte character: keep the bad bytes as lone
        # surrogates (strict decoding never yields them) and let the recovery below decide.
        bad = SyncError("invalid UTF-8 in {}: line {}: {}".format(path, number, exc))
        line = chunk.decode("utf-8", "surrogateescape")
    if not line.strip(" \t\r"):
        return [], None, []
    found, cut = [], None
    try:
        record = loads(line, bad is None)
    except ValueError as exc:
        error = SyncError("invalid JSON at {}:{}: {}".format(path, number, exc))
        try:
            found, cut = salvage(line, bad, notes, number) or ([], exc if cut_short(line, exc) else None)
        except SyncError as invalid:
            error = invalid
    else:
        if bad is None:
            if not isinstance(record, dict):
                raise SyncError("expected object at {}:{}".format(path, number))
            return [record], None, []
        error = bad  # invalid bytes inside a record that is otherwise complete
    if last and (bad is not None or not line.endswith("\r")):
        if found and cut is None:
            return found, None, notes
        return found, None, (notes if found else []) + ["incomplete trailing record deferred"]
    if not found and cut is None and not notes:
        raise error
    return found, cut, notes


def parse_lines(path, lines, unused, room):
    """(records, issues) of a JSONL transcript, given as split_lines does."""
    records, issues, truncated = [], [], None
    for number, (chunk, last) in enumerate(lines, 1):
        if number == 1 and chunk.startswith(codecs.BOM_UTF8):
            chunk = chunk[len(codecs.BOM_UTF8):]
        skip, found, cut = unused and len(records) >= LEADING and nobody_uses(chunk, unused), [], None
        complete = skip and whole(chunk)
        if not complete:
            if not skip:
                room.add(len(chunk) + (not last), path)
            found, cut, notes = decode_line(path, number, chunk, last)
            complete = bool(found)
            issues.extend(notes)
        if truncated is not None and complete:
            issues.append("record cut short at line {} dropped; later records were kept".format(truncated[0]))
            truncated = None
        if not skip:
            records.extend(found)
        if cut is not None:
            if truncated is not None:
                raise SyncError("invalid JSON at {}:{}: {}".format(path, number, cut))
            # A crash can cut a record short; it is skipped only once the writer is seen to continue.
            truncated = (number, cut)
    if truncated is not None:
        raise SyncError("invalid JSON at {}:{}: {}".format(path, truncated[0], truncated[1]))
    return records, issues


def parse_document(path, raw):
    """The records of a single-document .json transcript."""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SyncError("invalid UTF-8 in {}: {}".format(path, exc))
    try:
        value = loads(text, True)
    except ValueError as exc:
        raise SyncError("invalid JSON in {}: {}".format(path, exc))
    if isinstance(value, dict) and "export_schema_version" in value and value["export_schema_version"] != 1:
        raise SyncError("unsupported Muse export schema version: {}".format(value["export_schema_version"]))
    if isinstance(value, dict) and "events" in value:
        value = value["events"]
    elif isinstance(value, dict):
        value = [value]
    if not isinstance(value, list) or any(not isinstance(r, dict) for r in value):
        raise SyncError("expected JSON records in {}".format(path))
    return value


def read_records(path, unused=None, room=None):
    """Read a consistent snapshot; only an invalid, unterminated tail is deferred.

    JSONL transcripts are append-only, so the bytes up to the size seen at open stay
    valid while a harness keeps writing: they are read from the open handle and kept
    when the same file has not shrunk. A single-document .json must be unchanged.

    They are read line by line, so memory holds the records and not the file. Those that
    unused names (see Adapter.unused) are left out, and most of them not even decoded.
    """
    path = Path(path)
    suffix = path.suffix.lower()
    room = Room() if room is None else room
    limit = MAX_FILE_BYTES if unused and suffix != ".json" else MAX_TRANSCRIPT_BYTES
    size, sha, failure = 0, hashlib.sha256(), None

    def counted(blocks):
        nonlocal size
        for block in blocks:
            size += len(block)
            if size > limit:
                raise transcript_too_large(path, limit)
            sha.update(block)
            yield block

    with path.open("rb", buffering=0) as stream:
        before = os.fstat(stream.fileno())
        if before.st_size > limit:
            raise transcript_too_large(path, limit)
        if suffix == ".zst":
            declared = frame_content_size(stream.read(18))
            if declared is not None and declared > limit:
                raise transcript_too_large(path, limit)
            stream.seek(0)
        with closing(content_blocks(path, stream, None if suffix == ".zst" else before.st_size)) as blocks:
            try:
                if suffix == ".json":
                    records, issues = parse_document(path, b"".join(counted(blocks))), []
                else:
                    records, issues = parse_lines(path, split_lines(counted(blocks), path, room.limit), unused, room)
            except SyncError as exc:
                failure = exc
    after = path.stat()
    same = (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)
    if suffix in (".json", ".zst"):
        consistent = same and (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    else:
        # Only growth is an append. An unchanged size with a new mtime is an in-place rewrite,
        # and a smaller file was rewritten even when a coarse clock kept its mtime.
        consistent = same and (failure is not None or size == before.st_size) and (
            after.st_size > before.st_size or (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns))
    if not consistent:
        raise SyncError("transcript changed while reading; retry: {}".format(path))
    if failure is not None:
        raise failure  # what the file holds, not what a rewrite left half done
    return records, issues, sha.hexdigest()


ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def zstd_content_size(path):
    """The decompressed size the first frame header of a .zst file declares, or None."""
    try:
        with open(str(path), "rb") as handle:
            return frame_content_size(handle.read(18))
    except OSError:
        return None


def frame_content_size(head):
    if len(head) < 6 or head[:4] != ZSTD_MAGIC:
        return None
    descriptor = head[4]
    single = (descriptor >> 5) & 1
    position = 5 + (0 if single else 1) + (0, 1, 2, 4)[descriptor & 3]
    size = (1 if single else 0, 2, 4, 8)[descriptor >> 6]
    if not size or len(head) < position + size:
        return None
    value = int.from_bytes(head[position:position + size], "little")
    return value + 256 if size == 2 else value


def find_program(name):
    """A program on the absolute PATH entries, never in the current directory: on Windows,
    shutil.which searches the current directory first, where an untrusted checkout could
    plant the program. PATHEXT is applied explicitly (Python 3.8's which ignores it for
    a name with a directory), and symlinked directories are compared resolved."""
    try:
        cwd = os.path.normcase(os.path.realpath(os.getcwd()))
    except OSError:
        cwd = None  # a removed directory cannot hold a planted program
    extensions = [""]
    if os.name == "nt":
        # As shutil.which: the bare name only when it already carries an executable extension.
        pathext = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if e]
        extensions = ([""] if any(name.upper().endswith(e.upper()) for e in pathext) else []) + pathext
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        try:
            resolved = os.path.normcase(os.path.realpath(entry))
        except OSError:
            resolved = os.path.normcase(os.path.abspath(entry))  # unreachable (a network share): compare as written
        if cwd is not None and resolved == cwd:
            continue
        for extension in extensions:
            candidate = os.path.join(entry, name + extension)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


_ZSTD = []


def transcript_too_large(path, limit):
    return TranscriptTooLarge("transcript exceeds the {:g} MiB read limit: {}".format(limit / (1 << 20), path))


def read_zstd(path, stream, limit, *, require_complete=False):
    """Decode up to limit bytes. Cleanup requires a decoder that can check every frame."""
    data = bytearray()
    with closing(zstd_blocks(path, stream, require_complete=require_complete)) as blocks:
        for block in blocks:
            if len(data) + len(block) > limit:
                raise transcript_too_large(path, limit)
            data.extend(block)
    return data


def zstd_blocks(path, stream, *, require_complete=False):
    """The decoded content of a zstd file, block by block."""
    try:
        from compression import zstd
    except ImportError:
        zstd = None
    if zstd is not None:
        try:
            with zstd.ZstdFile(stream) as decoded:
                yield from plain_blocks(decoded)
        except (zstd.ZstdError, EOFError, OSError) as exc:
            raise SyncError("cannot decompress {}: {}".format(path, exc))
        if stream.tell() == 0:
            raise SyncError("cannot decompress {}: empty file".format(path))
        return
    try:
        import zstandard
    except ImportError:
        yield from zstd_command_blocks(path, stream)
        return

    # stream_reader can accept a truncated final frame. decompressobj exposes EOF
    # but has no output limit. At most 1 KiB of input limits the output of even
    # a run of 4-byte RLE blocks to about 32 MiB per call.
    try:
        decompressor = zstandard.ZstdDecompressor()
        decoder = decompressor.decompressobj()
        if not hasattr(decoder, "eof"):
            if require_complete:
                raise SyncError("cannot verify all zstd frames in {} with this decoder".format(path))
            # Older releases could only report one frame. Keep that behavior
            # using their bounded streaming interface.
            yield from decompressor.read_to_iter(stream)
            return
        for block in iter(lambda: stream.read(1024), b""):
            while block:
                if decoder.eof:
                    decoder = decompressor.decompressobj()
                yield decoder.decompress(block)
                block = decoder.unused_data
    except zstandard.ZstdError as exc:
        raise SyncError("cannot decompress {}: {}".format(path, exc))
    if not decoder.eof:
        raise SyncError("cannot decompress {}: empty or truncated file".format(path))


def zstd_command_blocks(path, stream):
    command = find_program("zstd")
    if command is None:
        raise SyncError("reading compressed {} needs Python 3.14, the zstandard package, or the zstd command".format(path))
    import subprocess
    from threading import Timer

    # Input is already a file. A separate stderr file lets us read bounded stdout
    # without waiting for a feeder thread or filling either process pipe.
    with tempfile.TemporaryFile() as errors:
        try:
            with subprocess.Popen([command, "-dc"], stdin=stream, stdout=subprocess.PIPE, stderr=errors,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
                try:
                    block = True
                    while block:
                        # Against a command that hangs. The time the caller takes for a block does not count.
                        timer = Timer(300, process.kill)
                        timer.start()
                        try:
                            block = process.stdout.read(BLOCK)
                            status = None if block else process.wait()
                        finally:
                            timer.cancel()
                        yield block
                finally:
                    if process.poll() is None:
                        process.kill()
        except (OSError, subprocess.SubprocessError) as exc:
            raise SyncError("cannot decompress {}: {}".format(path, exc))
        if status:
            errors.seek(0)
            detail = errors.read(4096).decode("utf-8", "replace").strip()
            raise SyncError("cannot decompress {}: {}".format(path, detail or "zstd exited with status " + str(status)))


def read_zstd_head(path, stream, size):
    """The first line of a zstd stream, at most size bytes of it, decoding little beyond that; None
    when only the zstd command could decode it."""
    try:
        from compression import zstd
        decoded, error = zstd.ZstdFile(stream), zstd.ZstdError
    except ImportError:
        try:
            import zstandard
        except ImportError:
            return None
        decoded = BufferedReader(zstandard.ZstdDecompressor().stream_reader(stream, read_across_frames=True))
        error = zstandard.ZstdError
    try:
        with decoded:
            return decoded.readline(size)
    except (error, EOFError, OSError) as exc:
        raise SyncError("cannot decompress {}: {}".format(path, exc))


def zstd_first_line(path, size):
    """The first line (at most size bytes) of a zstd file, with whichever decoder there is."""
    with Path(path).open("rb") as stream:
        line = read_zstd_head(path, stream, size)
        if line is not None:
            return line
        command = find_program("zstd")
        if command is None:
            raise SyncError("no zstd decoder for " + str(path))
        import subprocess
        with subprocess.Popen([command, "-dc"], stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
            try:
                return process.stdout.readline(size)
            finally:
                process.kill()


def zstd_available():
    """Whether some zstd decoder exists here (checked once per process)."""
    if not _ZSTD:
        try:
            from compression import zstd  # noqa: F401
            _ZSTD.append(True)
        except ImportError:
            try:
                import zstandard  # noqa: F401
                _ZSTD.append(True)
            except ImportError:
                _ZSTD.append(find_program("zstd") is not None)
    return _ZSTD[0]


def zstd_decompress(path, data):
    """The content of a zstd file: Python 3.14's compression.zstd, else zstandard, else the zstd command."""
    try:
        from compression import zstd
    except ImportError:
        zstd = None
    if zstd is not None:
        try:
            return zstd.decompress(data)
        except Exception as exc:  # compression.zstd.ZstdError and friends
            raise SyncError("cannot decompress {}: {}".format(path, exc))
    try:
        import zstandard
    except ImportError:
        zstandard = None
    if zstandard is not None:
        # Frame by frame, refusing empty or truncated input as compression.zstd and zstd do.
        if not data:
            raise SyncError("cannot decompress {}: empty file".format(path))
        parts = []
        try:
            while data:
                stream = zstandard.ZstdDecompressor().decompressobj()
                parts.append(stream.decompress(data))
                if getattr(stream, "eof", None) is None:
                    # An older zstandard cannot tell where a frame ends; read one frame as before.
                    return parts[0]
                if not stream.eof:
                    raise SyncError("cannot decompress {}: truncated".format(path))
                data = stream.unused_data
        except (zstandard.ZstdError, AttributeError) as exc:
            raise SyncError("cannot decompress {}: {}".format(path, exc))
        return b"".join(parts)
    command = find_program("zstd")
    if command is None:
        raise SyncError("reading compressed {} needs Python 3.14, the zstandard package, or the zstd command".format(path))
    import subprocess
    try:
        result = subprocess.run([command, "-dc"], input=data, capture_output=True, timeout=300,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as exc:
        raise SyncError("cannot decompress {}: {}".format(path, exc))
    if result.returncode:
        raise SyncError("cannot decompress {}: {}".format(path, result.stderr.decode("utf-8", "replace").strip()))
    return result.stdout


def appended_matches(path, start, pattern, chunk=1 << 20):
    """Whether the bytes of path after offset start match a compiled bytes pattern."""
    with open(str(path), "rb") as stream:
        stream.seek(start)
        carry = b""
        while True:
            block = stream.read(chunk)
            if not block:
                return False
            data = carry + block
            if pattern.search(data):
                return True
            carry = data[-256:]


# What a record cut inside its last token ends with: part of true/false/null, a number, or a
# \\u escape (the line is also cut short then, not malformed).
PARTIAL_TOKEN = re.compile(r'(?:t(?:ru?)?|f(?:a(?:ls?)?)?|n(?:ul?)?|-?\d*(?:\.\d*)?(?:[eE][-+]?\d*)?|"(?:[^"\\]|\\.)*\\u[0-9a-fA-F]{0,3})')


def cut_in_escape(line, exc):
    """Whether a JSON error is a record cut inside an escape (whatever the string held before):
    in a \\uXXXX escape, or right after its backslash with NUL padding after it."""
    tail = line.rstrip(" \t\r\x00")[exc.pos:]
    if exc.msg.startswith("Invalid \\escape"):
        return tail == "\\"
    # Older Pythons report an escape that is complete but ends the line, too.
    return exc.msg.startswith("Invalid \\uXXXX escape") and re.fullmatch(r"\\?u[0-9a-fA-F]{0,4}", tail) is not None


def cut_in_token(line, position):
    """Whether a JSON error at position is a record cut inside its final token."""
    text = line.rstrip(" \t\r\x00")
    start = max(text.rfind(c, 0, max(position, 1)) for c in ':,[') + 1
    tail = text[start:].lstrip()
    return bool(tail) and position >= start and PARTIAL_TOKEN.fullmatch(tail) is not None


# Bytes that were not UTF-8, as surrogateescape keeps them; strict decoding never yields these.
ESCAPED_BYTE = re.compile("[\udc80-\udcff]")


def cut_short(line, exc):
    """Whether a JSON error is a record that ends too early, not one that is malformed."""
    # Power loss can also leave NUL padding where the rest of the record should be.
    return exc.msg.startswith("Unterminated string") or exc.pos >= len(line.rstrip(" \t\r\x00")) \
        or cut_in_token(line, exc.pos) or cut_in_escape(line, exc)


# What can stand between the records of one line, and how a record starts.
PADDING = re.compile("[ \t\r\0]*")
RECORD_START = re.compile(r'\{\s*"')
FIRST_KEY = re.compile(r'\{\s*"([^"\\]*)"')
# One of these is in every record of a conversation, whatever harness wrote it.
RECORD_STAMPS = ("uuid", "timestamp", "recorded_at", "created_at")
# What a cut record can leave from the place where its JSON fails up to the cut.
TORN_TOKEN = re.compile(PARTIAL_TOKEN.pattern + r"|\\?(?:u[0-9a-fA-F]{0,4})?")


def next_start(line, position, failed):
    """(offset, whether only a record can start there) of the next object in a line whose JSON from
    position on fails at failed (None: at an unknown place); None when there is none.

    A cut record is valid JSON up to the cut or up to the token it was cut in, so it fails right where the
    next record starts. One cut inside a string takes that record's "{" into the string, which then ends
    at the record's first quote.
    """
    if failed is not None:
        opening = line.rfind("{", position + 1, failed)
        if opening >= 0 and RECORD_START.fullmatch(line, opening, failed):
            return opening, True
    match = RECORD_START.search(line, position + 1 if failed is None else failed)
    if match is None:
        return None
    return match.start(), failed is not None and bool(TORN_TOKEN.fullmatch(line[failed:match.start()].rstrip(" \t\r\x00")))


def decoding_work(exc, position, end):
    """The characters it took to find a JSON error from position on: an unterminated string is scanned
    to the end of the line, and creating the error scans the line up to it."""
    return (end if exc.msg.startswith("Unterminated string") else max(exc.pos, position + 1)) - position + exc.pos // 32


def last_value(decoder, line, position, failed, budget):
    """((offset, whether it is a record by its keys) of the object that a cut record at position has right
    before its JSON fails, or None; the work done, which ends at about budget).

    A record that was cut just before a value seems to have the next record as that value. A record has a
    stamp and the key that the cut one starts with; the messages and payloads inside records lack one or both.
    """
    start, stop, work = position + 1, position + len(line[position:failed].rstrip(" \t\r")), 0
    while line[stop - 1] == "}" and work <= budget:
        match = RECORD_START.search(line, start, stop)
        if match is None:
            break
        try:
            value, after = decoder.raw_decode(line, match.start())
        except (ValueError, RecursionError) as exc:  # it holds the place of the cut itself
            work += decoding_work(exc, match.start(), len(line)) if isinstance(exc, json.JSONDecodeError) else stop - match.start()
            start = match.start() + 1
            continue
        work += after - match.start()
        if after == stop:
            first = FIRST_KEY.match(line, position)
            return (match.start(), first is not None and first.group(1) in value and any(key in value for key in RECORD_STAMPS)), work
        start = after
    return None, work


def complete_records(line):
    """The complete records on a damaged line, in order: ([(object, start, stop)], how many of them
    follow a dropped fragment (None: nothing was dropped), the JSON error of a record cut short at
    the end or None). None when the line is one cut record, or malformed in another way.

    An object that can be a value inside a cut record is taken for one, as a single cut record can also be
    one that is still being written. After another fragment on the line its keys decide, see last_value.
    """
    decoder, end = json.JSONDecoder(), len(line.rstrip(" \t\r\x00"))
    position = PADDING.match(line).end()
    kept, successors = [], 0 if "\0" in line[:position] else None
    # position follows a complete record; or nothing but cut records since one; it can be a value inside a fragment
    joined, torn, nested = True, True, False
    # The work is bounded. A cut record is decoded up to the next one only, so many of them cost the
    # length of the line; what fails at an unknown place (nested too deeply) is scanned to the end.
    work, bound = 0, 32 * len(line) + 4096
    while position < end:
        if work > bound:
            return None
        if joined and kept and line[position] == ",":
            # Nothing is open after a complete record, so the comma is what is left between it and the next one.
            following = RECORD_START.match(line, PADDING.match(line, position + 1).end())
            if following is not None:
                position, successors = following.start(), successors or 0
        error = failed = held = None
        deep = False
        try:
            value, stop = decoder.raw_decode(line, position)
        except json.JSONDecodeError as exc:
            error, failed = exc, max(exc.pos, position + 1)
            work += decoding_work(exc, position, end)
            if successors is not None:
                held, cost = last_value(decoder, line, position, failed, bound - work)
                work += cost
        except (ValueError, RecursionError) as exc:
            deep = isinstance(exc, RecursionError)
            work += end - position
        else:
            work += stop - position
            following = PADDING.match(line, stop).end()
            # After a fragment, an object that JSON continues behind is a value in something damaged.
            if isinstance(value, dict) and (joined or following >= end or not nested and line[following] not in ",:]}"):
                kept.append((value, position, stop))
                successors = None if successors is None else successors + 1
                position, joined, torn, nested = following, True, True, False
                continue
            failed = stop
        joined, following = False, position
        if held is not None and held[1]:
            position, nested = held[0], False
            continue
        while True:
            found = next_start(line, following, failed) if failed is None or failed < end else None
            if found is None:
                cut = torn and error is not None and line[position] == "{" and cut_short(line, error)
                if cut and held is not None:
                    return kept, successors, None  # dropped like the fragment before it, not refused if nothing follows
                return (kept, successors, error) if cut and (kept or successors is not None) else None
            following, certain = found
            before = following - 1
            while line[before] in " \t\r\x00":
                before -= 1
            nested = not certain and line[before] in ":,["
            if not (nested and deep):
                break
            failed = None  # inside a record nested too deeply to judge: its values are not records
        position, successors, torn = following, successors or 0, torn and certain
    return (kept, successors, None) if kept else None


def salvage(line, bad, issues, number):
    """(records, JSON error of a record cut short after them or None) of a line that is not one JSON
    object, or None when it is not several records either.

    Interleaved writers and crashes leave several records on one line, some of them cut off, or NUL
    padding. Every complete one is kept and only the fragments are dropped. A kept record holding
    bytes that were not UTF-8 makes the line invalid (raises bad); this is checked before any scrubbing.
    """
    found = complete_records(line)
    if found is None:
        return None
    kept, successors, cut = found
    if bad is not None and any(ESCAPED_BYTE.search(line, start, stop) for _, start, stop in kept):
        raise bad
    try:
        records = [scrub(value) if SURROGATE_ESCAPE.search(line, start, stop) else value for value, start, stop in kept]
    except RecursionError:
        return None  # nested too deeply to be a record; refused like any invalid line
    if successors is not None:
        if kept or cut is None:  # else all there is to say is that a record was cut short, see parse_lines
            issues.append("torn record at line {} dropped".format(number) + (
                "" if not kept else "; its complete successor was kept" if successors == 1 else "; the complete records beside it were kept"))
    elif len(kept) > 1:
        issues.append("{} records joined on line {} were split".format("two" if len(kept) == 2 else len(kept), number))
    elif cut is None:
        issues.append("NUL padding after the record at line {} ignored".format(number))
    return records, cut


def native_places(target):
    """Where the file written at target can be: there, as the .zst Codex compresses a cold rollout
    into, or in archived_sessions/ after `codex archive`. Codex keeps its modification time."""
    path = Path(target)
    places = [path]
    if len(path.parts) >= 5 and path.parts[-5] == "sessions":
        places.append(path.parents[4] / "archived_sessions" / path.name)
    return places[:1] + [Path(str(places[0]) + ".zst")] + [p for a in places[1:] for p in (a, Path(str(a) + ".zst"))]


def atomic_write(path, data, expected=None, replace=False):
    """Unknown destinations are never replaced. expected is the owned baseline.

    A symlinked destination is written through, so the link and its target stay in place.
    data: bytes, or Streamed. Returns its digest.
    """
    path, data = Path(path), streamed(data)
    if path.is_symlink():
        path = Path(os.path.realpath(str(path)))
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if data.matches(path):
            return data.sha
        if not replace and (expected is None or file_sha(path) != expected):
            raise SyncError("refusing to overwrite unowned or continued file: {}".format(path))
    fd, temporary = tempfile.mkstemp(prefix=TEMPORARY_PREFIX, dir=str(path.parent))
    try:
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as stream:
            stream.writelines(data)
            stream.flush()
            os.fsync(stream.fileno())
            written = file_state(os.fstat(stream.fileno()))
        if path.exists():
            if not replace and (expected is None or file_sha(path) != expected):
                # Identical artifacts can be reused, never adopted as writable ownership.
                if data.matches(path):
                    return data.sha
                raise SyncError("destination changed before commit: {}".format(path))
            os.replace(temporary, path)
        else:
            # Exclusive creation prevents replacing a file created by a concurrent harness.
            # link is atomic on supported filesystems; fall back to exclusive open.
            try:
                os.link(temporary, path)
            except FileExistsError:
                raise SyncError("destination appeared during commit: {}".format(path))
            except OSError as exc:
                if os.name == "nt":
                    # Windows rename refuses existing destinations, unlike POSIX rename.
                    try:
                        os.rename(temporary, path)
                    except FileExistsError:
                        raise SyncError("destination appeared during commit: {}".format(path))
                else:
                    # No hard links here (FAT, exFAT, some FUSE and network mounts). An exclusively
                    # created copy still never replaces a file a concurrent harness created.
                    exclusive_copy(path, file_pieces(temporary))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    data.verified = written
    return data.sha
