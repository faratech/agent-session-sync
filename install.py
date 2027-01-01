#!/usr/bin/env python3
"""agent-session-sync installer: install, or update an existing install in place.

    curl -fsSL https://raw.githubusercontent.com/faratech/agent-session-sync/main/install.py | python3 -
    python3 install.py [--ref TAG|BRANCH|SHA] [--source CHECKOUT] [--dry-run]

Only Python 3.8+ is required. The installer

1. fetches the newest release, or the given ref, pinned to one commit (or uses --source),
   and checks that it is, file by file, a release this project signed (or takes --unsigned),
2. installs it into a stable managed location -- or, when agent-session-sync
   is already a uv or pipx tool, upgrades that tool instead,
3. detects the automation already in place (v1 or v2 cron lines, scheduled
   tasks, harness hooks, the memory companion), and
4. re-points exactly that automation at the new code, keeping its state
   directory and captured configuration.

Machines that only use the CLI get new code and no new automation.
"""
import argparse
import contextlib
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from pathlib import Path, PureWindowsPath

REPO = "faratech/agent-session-sync"
API = "https://api.github.com/repos/" + REPO
TARBALL = "https://codeload.github.com/" + REPO + "/tar.gz/"
DOWNLOADS = "https://github.com/" + REPO + "/releases/download"
SHA = re.compile(r"^[0-9a-f]{40}$")
WINDOWS = os.name == "nt"


class Later(OSError):
    """Nothing is wrong, but it cannot be done now."""


class Unsigned(Exception):
    """A download that is not a release of this project."""


# The public keys that releases are signed with: RSA moduli, for the exponent 65537. The private ones are not on GitHub:
# whoever takes over the repository, its workflows or the connection still cannot make a copy run their code.
KEYS = (
    int("b44e678463ceaa2839a73f6ee37b88f1a8f1c7520ca013f7363d2964cceb395e808bf02760f3c11eb0695c7b2d27cf357ac950e7bbdcb46793d8e01b59133790"
        "f0c05d9c8fef304e524e96cf4b3ef34eb85530d35fb366b8ce5bce91d8ebc1c6c0e490737e75b2217cb00a810b63065a8cd701f13face79de7947e2d6360cf48"
        "8844df0dc8db3ac543da98f63268623cf83f5e030ce49a061bccc44d6ad15b8aa12c468a72a08029ac3070c9034431fc8bbca775a6650e2253f635b5ec2c4c38"
        "1bc521f1c325f6d236e3487c673e583c2a292f5999a56e92d510acb78c8d484aa3526ac9ae443ed7ecd3f7580757a6b1e9061b519581c4388fcd752899b32125"
        "f11381ff7fd3a9b29a2b2096f56c61bb0835220731b2a756f01169efe46244a0926d6139649460ff993bfc965e6c35ed0d9e4f14da1d36e6cb23b78e4fc39ec3"
        "fdc77810c42ee9c2f51ed534b685d2d9ffb39dd02cc646bea6152654807834dceed46260f4f112b2033c2e3dbb68d3d924934177107d2be799682b547a8ae393", 16),
)
DOWNLOAD_BYTES = 64 << 20
TRY_LATER = 75  # the exit status of an unattended update that got no download, or no moment without a sync


def say(message):
    print(message, flush=True)


def fetch(url, timeout=60):
    """timeout is for each answer of the server; all of them get ten times that."""
    request = urllib.request.Request(url, headers={"User-Agent": "agent-session-sync-installer"})
    data, end = bytearray(), time.monotonic() + 10 * timeout
    with urllib.request.urlopen(request, timeout=timeout) as response:
        declared = response.headers.get("Content-Length")
        while True:
            piece = response.read1(1 << 16)
            if not piece:
                break
            data += piece
            if len(data) > DOWNLOAD_BYTES or time.monotonic() > end:
                raise OSError("{} is too large or too slow; stopped after {} bytes".format(url, len(data)))
    if declared is not None and len(data) != int(declared):
        raise OSError("short read from {}: {} of {} bytes".format(url, len(data), declared))
    return bytes(data)


def resolve(ref):
    """Branch or tag -> commit; raw branch URLs can be served minutes stale."""
    if SHA.match(ref):
        return ref
    sha = json.loads(fetch(API + "/commits/" + urllib.parse.quote(ref, safe="/"), timeout=20).decode("utf-8")).get("sha", "")
    if not SHA.match(sha):
        raise OSError("cannot resolve {} to a commit".format(ref))
    return sha


def newest_release():
    """The tag of the newest published release."""
    tag = json.loads(fetch(API + "/releases/latest", timeout=20).decode("utf-8")).get("tag_name")
    if not isinstance(tag, str) or not tag:
        raise ValueError("no release found")
    return tag


# signed() and manifest() are also in agent_session_sync/releases.py: this file has to work alone.
def signed(data, signatures):
    """Whether one of the signatures, in hexadecimal and one a line, is of data and by one of KEYS (RSA, PKCS #1 v1.5,
    SHA-256). The whole block is compared with the only right one: reading the digest out of it lets forged ones pass."""
    digest = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(data).digest()
    for key in KEYS:
        block = b"\0\1" + b"\xff" * ((key.bit_length() + 7) // 8 - 3 - len(digest)) + b"\0" + digest
        for signature in signatures.split()[:8]:
            if re.fullmatch(rb"[0-9a-f]{1,2048}", signature) and pow(int(signature, 16), 65537, key) == int.from_bytes(block, "big"):
                return True
    return False


def manifest(tag, timeout):
    """The files of a release and their SHA-256, as its maintainer signed them (see docs/releasing.md)."""
    url = "{}/{}/release.json".format(DOWNLOADS, urllib.parse.quote(tag, safe=""))
    try:
        data, signatures = fetch(url, timeout), fetch(url + ".sig", timeout)
    except OSError as exc:
        if getattr(exc, "code", None) == 404:
            raise Unsigned("{} is not a signed release".format(tag))
        raise
    if not signed(data, signatures):
        raise Unsigned("the signature of {} is not by this project".format(tag))
    release = json.loads(data.decode("utf-8"))
    if (release["repository"], "v" + release["version"]) != (REPO, tag):
        raise Unsigned("what is signed as {} is {} {}".format(tag, release["repository"], release["version"]))
    return release["files"]


def extract(data, destination):
    """Unpack a GitHub tarball, refusing links and paths outside the tree."""
    destination = Path(destination)
    inside = os.path.realpath(str(destination))
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        members = archive.getmembers()
        if not members:
            raise OSError("empty source archive")
        root = members[0].name.split("/", 1)[0]
        for member in members:
            parts = member.name.rstrip("/").split("/")
            # Every component must be an ordinary name: an empty one ("root//tmp/x") would make
            # the rest absolute, and on Windows a backslash or drive colon is a separator too.
            unsafe = (parts[0] != root or member.name.startswith("/") or "\\" in member.name or ":" in member.name
                      or any(part in ("", ".", "..") for part in parts[1:]))
            if unsafe or not (member.isfile() or member.isdir()):
                if member.issym() or member.islnk():
                    continue  # the project ships no links
                raise OSError("unsafe path in source archive: " + member.name)
            relative = "/".join(parts[1:])
            if not relative:
                continue
            target = destination / relative
            if os.path.commonpath([inside, os.path.realpath(str(target))]) != inside:
                raise OSError("unsafe path in source archive: " + member.name)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as source, open(str(target), "wb") as stream:
                    shutil.copyfileobj(source, stream)


def stage_from(source, destination):
    """Copy only what the installed tool needs from a checkout."""
    source, destination = Path(source), Path(destination)
    shutil.copytree(str(source / "agent_session_sync"), str(destination / "agent_session_sync"),
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for name in ("agent-session-sync.py", "memory-sync.py", "install.py", "pyproject.toml", "README.md", "LICENSE"):
        if (source / name).is_file():
            shutil.copy2(str(source / name), str(destination / name))


def contents(tree):
    """Every file of a tree and its SHA-256."""
    return {path.relative_to(str(tree)).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() for path in Path(tree).rglob("*") if path.is_file()}


def verify(tree, ref):
    """Refuse a downloaded tree, before any of it runs, that is not the signed release it says it is.

    A commit can be given for a release: `update` of 2.4.1 and earlier hands on only that."""
    tag = "v" + declared_version(tree)
    if tag != ref and not SHA.match(ref):
        raise Unsigned("it contains " + tag)
    expected, found = manifest(tag, 60), contents(tree)
    different = sorted(name for name in set(expected) | set(found) if expected.get(name) != found.get(name))
    if different:
        raise Unsigned("it is not {} as it was signed: {}".format(tag, ", ".join(different[:5])))


def vet(tree):
    """Refuse a tree that is not a complete, compiling copy of this project."""
    tree = Path(tree)
    for required in ("agent_session_sync/__init__.py", "agent_session_sync/cli.py", "agent-session-sync.py", "memory-sync.py"):
        if not (tree / required).is_file():
            raise OSError("source is missing " + required)
    for path in list(tree.glob("agent_session_sync/*.py")) + [tree / "agent-session-sync.py", tree / "memory-sync.py"]:
        compile(path.read_bytes(), str(path), "exec")
    version = declared_version(tree)
    if not version:
        raise OSError("source does not declare a version")
    return version


def declared_version(tree):
    match = re.search(r'__version__ = "([^"]+)"', (Path(tree) / "agent_session_sync/__init__.py").read_text(encoding="utf-8"))
    return match.group(1) if match else ""


def data_home():
    if WINDOWS:
        return Path(os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData/Local")) / "agent-session-sync"
    return Path(os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share")) / "agent-session-sync"


def bin_dir(prefix):
    return prefix / "bin" if WINDOWS else Path.home() / ".local/bin"


def tool_manager():
    """'uv' or 'pipx' when agent-session-sync is already installed as that tool."""
    for name, listing in (("uv", ["uv", "tool", "list"]), ("pipx", ["pipx", "list", "--short"])):
        if shutil.which(name):
            try:
                out = subprocess.run(listing, capture_output=True, text=True, timeout=60).stdout
            except (OSError, subprocess.SubprocessError):
                continue
            if re.search(r"^agent-session-sync\b", out, re.M):
                return name
    return None


def load(tree):
    """Import the package of this tree, whatever copy was imported before."""
    for name in [m for m in sys.modules if m == "agent_session_sync" or m.startswith("agent_session_sync.")]:
        del sys.modules[name]
    sys.path.insert(0, str(tree))
    try:
        import agent_session_sync  # noqa: F401
    finally:
        sys.path.pop(0)


def detect(tree, state_dir=None):
    """Automation currently installed, judged by the new code's ownership rules."""
    load(tree)
    from agent_session_sync import automation, discovery, legacy, ownership
    from agent_session_sync.io import SyncError
    found = {"scheduler": False, "hooks": False, "memories": False, "checkouts": set()}
    named = {ownership.SESSION: {}, ownership.MEMORY: {}}  # state directories, with where each was seen

    def note(command, place):
        owner = ownership.command_owner(command)
        if owner is None:
            return None
        words = _owned_words(command, ownership)
        # A command running a script inside a git checkout of this repo is a developer install.
        for token in words:
            if token.endswith(("agent-session-sync.py", "memory-sync.py")):
                checkout = _checkout(Path(token).parent)
                if checkout:
                    found["checkouts"].add(str(checkout))
        # A PowerShell line that is not in our own form can read as another path.
        value = None if words[0] == "&" else _state_option(words)
        if value:
            path = Path(value).expanduser()
            named[owner].setdefault(Path(os.path.realpath(str(path))), (path, []))[1].append(place)
        return owner

    def scan(paths):
        for path in sorted(paths):
            try:
                document = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            for command in _commands(document):
                owner = note(command, str(path))
                if owner == ownership.SESSION:
                    found["hooks"] = True
                elif owner == ownership.MEMORY:
                    found["memories"] = True

    if WINDOWS:
        for spec, key in ((legacy.session_spec(), "scheduler"), (legacy.memory_spec(), "memories")):
            found[key] = found[key] or legacy._task_exists(spec)
    elif shutil.which("crontab"):
        try:
            lines = legacy._crontab_read()
        except SyncError as exc:  # cron can be closed to this user, whose hooks work all the same
            lines = []
            say("note: {}; a schedule there is left as it is".format(exc))
        for line in lines:
            owner = ownership.cron_owner(line)
            if owner and not line.strip().startswith("#"):
                command = line.split(None, 1 if line.lstrip().startswith("@") else 5)[-1]
                note(command.replace("\\%", "%"), "crontab")  # cron's own escape
                found["scheduler" if owner == ownership.SESSION else "memories"] = True
    claude = Path(discovery.default_homes()["claude"]) / "settings.json"
    agy = Path.home() / ".gemini/config/hooks.json"
    copilot = Path(discovery.default_homes()["copilot"]) / "hooks/agent-session-sync.json"
    muse = Path(os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")) / "muse/settings.json"
    settings = {claude, agy, copilot, muse}
    scan(settings)
    # The automation keeps the directory its own commands name: the environment of this
    # shell can differ from the one that installed it.
    directories = list((named[ownership.SESSION] or named[ownership.MEMORY]).values())
    if len(directories) > 1:
        # Setup leaves the hooks of a harness that is gone as they are, so they can name an old one.
        gone = {str(path) for name, path in (("claude", claude), ("agy", agy), ("copilot", copilot), ("muse", muse))
                if not discovery.find_executable(name)}
        directories = [entry for entry in directories if not gone.issuperset(entry[1])] or directories
    found["ambiguous"], found["assumed"] = [], False
    if state_dir:
        directory = Path(state_dir).expanduser()
    elif len(directories) == 1 and directories[0][0].is_absolute():
        directory = directories[0][0]
    else:
        directory = discovery.state_dir()
        found["ambiguous"] = directories
        # Task Scheduler is asked only whether the task exists, not what it runs.
        found["assumed"] = WINDOWS and not directories and (found["scheduler"] or found["memories"])
    found.update(state_dir=directory, captured=directory / "automation-config.json")
    try:
        recorded = {Path(a.options["settings"]) for a in automation.recorded_adapters(directory)}
    except Exception:  # an unreadable record must not block an update
        recorded = set()
    scan(recorded - settings)
    return found


def _owned_words(command, ownership):
    """The words of an installed command, split the way this platform wrote it."""
    if isinstance(command, list):
        return command
    if re.fullmatch(r"&(?: '(?:[^']|'')*')+", command):  # our PowerShell form, which doubles every kind of apostrophe
        return [re.sub("(['\u2018\u2019\u201a\u201b])\\1", r"\1", word) for word in re.findall(r"'((?:[^']|'')*)'", command)]
    candidates = ownership._words(command)
    if WINDOWS:
        candidates.reverse()  # POSIX splitting would turn \\server\share into \server\share
    return next(words for words in candidates if ownership.command_owner(words))


def _state_option(words):
    """The --state-dir of a command; the last one counts, as in the CLI."""
    value = None
    for index, word in enumerate(words):
        if word == "--state-dir" and index + 1 < len(words):
            value = words[index + 1]
        elif word.startswith("--state-dir="):
            value = word.split("=", 1)[1]
    return value


def _commands(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("command", "bash", "powershell") and isinstance(item, (str, list)):
                yield item
            else:
                yield from _commands(item)
    elif isinstance(value, list):
        for item in value:
            yield from _commands(item)


def _checkout(path):
    """The root of a git checkout of this repo containing path, read without git."""
    path = Path(path).resolve()
    for candidate in [path] + list(path.parents):
        dot = candidate / ".git"
        if not dot.exists():
            continue
        gitdir = dot
        if dot.is_file():  # worktree pointer; its config lives in the common git dir
            match = re.match(r"gitdir:\s*(.+)", dot.read_text(encoding="utf-8", errors="replace").strip())
            gitdir = (candidate / match.group(1)).resolve() if match else dot
            common = gitdir / "commondir"
            if common.is_file():
                gitdir = (gitdir / common.read_text(encoding="utf-8").strip()).resolve()
        try:
            text = (gitdir / "config").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return candidate if REPO in text else None
    return None


def flush(tree):
    """Put a tree on the disk. A rename can get there long before the files' contents: after a power
    loss they would all be empty, and Python runs an empty program without an error."""
    for path in list(tree.rglob("*")) + [tree]:
        directory = path.is_dir()
        if WINDOWS:
            if directory:
                continue
            path.chmod(0o666)  # a copy of a read-only file is read-only too, and cannot be flushed
        descriptor = os.open(str(path), os.O_RDWR if WINDOWS else os.O_RDONLY)
        try:
            os.fsync(descriptor)
        except OSError:
            if not directory:  # not every file system can do that for a directory
                raise
        finally:
            os.close(descriptor)


def swap(staged, prefix):
    """Replace prefix/current with staged; a concurrent run sees one tree or the other.

    The replaced tree stays at prefix/previous until commit(). While staged cannot be moved into
    place, the replaced tree is moved back: hooks run it at any time.
    """
    current, previous = prefix / "current", prefix / "previous"
    restore(prefix)
    flush(staged)
    if previous.exists():  # one that commit() could not delete
        os.replace(str(previous), str(prefix / (".staging-" + uuid.uuid4().hex)))
    if not WINDOWS:
        staged.chmod(prefix.stat().st_mode & 0o777)  # it was private while it was made
    for attempt in range(10):
        try:
            if current.exists():
                os.replace(str(current), str(previous))
            try:
                os.replace(str(staged), str(current))
            except OSError:
                restore(prefix)
                raise
            break
        except OSError:
            # Windows refuses to rename a directory while a file inside is open.
            if attempt == 9:
                raise
            time.sleep(1)
    return current


def commit(prefix):
    previous = prefix / "previous"
    if previous.exists():
        shutil.rmtree(str(previous), ignore_errors=True)


def restore(prefix):
    """An installer that was killed between the two renames of swap() left no current."""
    if (prefix / "previous").exists() and not (prefix / "current").exists():
        os.replace(str(prefix / "previous"), str(prefix / "current"))


def sweep(prefix):
    """Remove what killed installers left behind."""
    for path in list(prefix.glob(".staging-*")) + list(prefix.glob(".download-*")):
        try:
            if time.time() - path.stat().st_mtime > 86400:
                shutil.rmtree(str(path), ignore_errors=True)
        except OSError:
            pass


def windows_launcher(script, executable, environ, encoding="oem"):
    """The bytes of a .cmd launcher.

    cmd.exe reads it in the console's code page, where a path that is not ASCII can turn into
    another one. Such a path is written through a profile variable, or for the script through the
    launcher's own directory."""
    def quoted(path):
        variable = ""
        if not path.isascii():
            for name in ("LOCALAPPDATA", "USERPROFILE"):
                base = (environ.get(name) or "").rstrip("\\")
                if base and path[:len(base)].lower() == base.lower() and path[len(base):].startswith("\\"):
                    variable, path = "%" + name + "%", path[len(base):]
                    break
        return '"{}{}"'.format(variable, path.replace("%", "%%"))
    lines = ["@echo off"]
    executable, target = quoted(str(executable)), quoted(str(script))
    if not target.isascii():
        # %~dp0 is the current directory when cmd found the launcher by a quoted name, except in a subroutine.
        lines += ["goto start", ":here", 'set "here=%~dp0"', "exit /b", ":start", "setlocal", "call :here"]
        target = '"%here%..\\{}\\{}"'.format(*PureWindowsPath(script).parts[-2:])
    body = "\r\n".join(lines + ["{} {} %*".format(executable, target), ""])
    try:
        return body.encode(encoding)
    except (LookupError, UnicodeError):  # characters the console's code page does not have
        return body.encode("utf-8")


def launchers(current, directory):
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for name, script in (("agent-session-sync", "agent-session-sync.py"), ("memory-sync", "memory-sync.py")):
        target = current / script
        if WINDOWS:
            path = directory / (name + ".cmd")
            body = windows_launcher(target, sys.executable, os.environ)
        else:
            path = directory / name
            body = '#!/bin/sh\nexec "{}" "{}" "$@"\n'.format(sys.executable, target).encode("utf-8")
        temporary = path.with_name("." + path.name + ".new")
        temporary.write_bytes(body)
        if not WINDOWS:
            temporary.chmod(0o755)
        os.replace(str(temporary), str(path))
        written.append(path)
    return written


def problem_starting(tree, state_dir=None):
    """Why this tree does not start, or None. With state_dir, it must also accept the configuration
    that the scheduled syncs and hooks there use."""
    command = [sys.executable, str(tree / "agent-session-sync.py")]
    command += ["--version"] if state_dir is None else ["--state-dir", str(state_dir), "--config", str(state_dir / "automation-config.json"),
                                                        "doctor", "--dry-run", "--json"]
    try:
        subprocess.run(command, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
    except subprocess.CalledProcessError as exc:
        said = [line for line in exc.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
        return said[-1].strip() if said else str(exc)
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    return None


def newer(version, than):
    """Whether the release X.Y.Z is above a version, which can be one made before a release (X.Y.Zrc1)."""
    release, other = re.match(r"(\d+)\.(\d+)\.(\d+)$", version), re.match(r"(\d+)\.(\d+)\.(\d+)(.*)", than, re.S)
    if not release or not other:
        return False
    pair = [tuple(map(int, match.groups()[:3])) for match in (release, other)]
    return pair[0] > pair[1] or pair[0] == pair[1] and other.group(4) != ""


def pin(staged, ref):
    """Note in a tree that the user chose it: unattended updates leave it alone. The note comes and
    goes with the tree, so any other installation ends that. `update` hands on commits, and names in
    the environment what the user typed, if anything. Returns the note."""
    chosen = os.environ.get("AGENT_SESSION_SYNC_PIN", "" if SHA.match(ref or "") else ref or "")
    if not chosen or not (staged / "agent_session_sync/releases.py").is_file():  # earlier versions do not update themselves
        return ""
    (staged / "pinned").write_text(chosen + "\n", encoding="utf-8")
    return chosen


@contextlib.contextmanager
def exclusive(directory):
    """While no sync runs, which would load parts of two versions, and no other installer. After load()."""
    from agent_session_sync import store
    if not Path(directory).is_dir():
        yield  # nothing has ever run there
        return
    lock = store.single_flight(directory, wait=2)
    try:
        lock.__enter__()
    except store.Busy:
        say("waiting for the running sync to finish")
        lock = store.single_flight(directory, wait=300)
        try:
            lock.__enter__()
        except store.Busy:
            raise Later("a sync is still running; try again later")
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def unattended(staged, version, prefix, state_dir, replaces):
    """What an installed sync asks for when it finds a newer release (see agent_session_sync/releases.py).

    Only the program is replaced, and only by a newer version that starts here and accepts the
    configuration in use. replaces: the version that asked; another one, or one that the user chose
    (see pin), was installed meanwhile and stays. Hooks and the schedule run whatever is in
    prefix/current. They stay as they are, since nobody is there to see what a refresh would add,
    remove or reset."""
    current = prefix / "current"
    if not state_dir or not (current / "agent_session_sync/__init__.py").is_file():
        say("not an installed copy: " + str(current))
        return 1
    problem = problem_starting(staged) or problem_starting(staged, Path(state_dir))
    if problem:
        say("{} does not start here: {}".format(version, problem))
        return 1
    load(staged)
    with exclusive(state_dir):
        before = declared_version(current)
        if before != replaces or (current / "pinned").exists():
            say("{} was installed meanwhile".format(before))
            return 0
        if not newer(version, before):
            say("{} is installed; {} is not newer".format(before, version))
            return 0
        swap(staged, prefix)
        commit(prefix)
    say("installed {} in place of {}".format(version, before))
    return 0


def automation_command(entry, found, dry_run):
    command = entry + ["install", "--state-dir", str(found["state_dir"])]
    if found["captured"].is_file():
        # Keep the data roots and options captured by the previous install.
        command += ["--config", str(found["captured"])]
    if not found["scheduler"]:
        command.append("--no-cron")
    if not found["hooks"]:
        command.append("--no-hooks")
    if found["memories"]:
        command.append("--memories")
    if dry_run:
        command.append("--dry-run")
    return command


def create_staging(prefix):
    """Create a private POSIX stage or a Windows stage inheriting the prefix ACL."""
    if not WINDOWS:
        return Path(tempfile.mkdtemp(prefix=".staging-", dir=str(prefix)))
    # Python 3.15 mkdtemp creates a protected owner-only DACL on Windows.
    # A normal directory inherits the install prefix permissions needed by hooks.
    for _ in range(10):
        path = prefix / (".staging-" + uuid.uuid4().hex)
        try:
            path.mkdir()
            return path
        except FileExistsError:
            continue
    raise FileExistsError("could not create a unique staging directory")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Install or update agent-session-sync and its existing automation.")
    parser.add_argument("--ref", default=None, help="tag of the release to install (default: the newest); with --unsigned, any branch, tag or commit")
    parser.add_argument("--unsigned", action="store_true", help="install a --ref that is not a signed release, on the word of GitHub and the connection")
    parser.add_argument("--source", help="install from this checkout instead of downloading")
    parser.add_argument("--prefix", help="managed install location (default: {})".format(str(data_home()).replace("%", "%%")))
    parser.add_argument("--state-dir", help="state directory of the existing automation")
    parser.add_argument("--managed", action="store_true", help="use the managed install even when a uv/pipx tool exists")
    parser.add_argument("--no-automation", action="store_true", help="update code only; leave cron and hooks untouched")
    parser.add_argument("--dry-run", action="store_true", help="show what would change without changing it")
    parser.add_argument("--unattended", metavar="VERSION", help=argparse.SUPPRESS)  # see unattended()
    args = parser.parse_args(argv)
    if sys.version_info < (3, 8):
        say("agent-session-sync needs Python 3.8 or newer")
        return 1
    if args.unsigned and not args.ref:
        parser.error("--unsigned needs --ref")
    if args.ref and not args.unsigned and not args.source and not re.match(r"v\d", args.ref) and not SHA.match(args.ref):
        say("{} is not a release, so it is not signed; nothing was changed. Add --unsigned to install it all the same.".format(args.ref))
        return 1
    here = Path(__file__).resolve().parent if "__file__" in globals() and Path(__file__).is_file() else None
    if args.source is None and args.ref is None and here and (here / "agent_session_sync/cli.py").is_file():
        args.source = str(here)
    prefix = Path(args.prefix).expanduser() if args.prefix else data_home()
    try:
        prefix.mkdir(parents=True, exist_ok=True)
        if not args.dry_run:
            sweep(prefix)
        staged = create_staging(prefix)
    except OSError as exc:  # `update` names the prefix of the copy it runs from, which can belong to another user
        say("cannot install into {}: {}".format(prefix, exc))
        return 1
    try:
        if args.source:
            say("source: " + str(Path(args.source).resolve()))
            stage_from(args.source, staged)
        else:
            ref = args.ref or "the newest release"
            try:
                ref = args.ref or newest_release()
                sha = resolve(ref)
                say("source: {} @ {} ({})".format(REPO, ref, sha[:12]))
                unpacked = Path(tempfile.mkdtemp(prefix=".download-", dir=str(prefix)))
                try:
                    extract(fetch(TARBALL + sha), unpacked)
                    stage_from(unpacked, staged)
                finally:
                    shutil.rmtree(str(unpacked), ignore_errors=True)
                if not args.unsigned:
                    verify(staged, ref)
            except Unsigned as exc:
                say("refusing {}@{}: {}".format(REPO, ref, exc))
                return 1
            except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError, EOFError, tarfile.TarError, zlib.error) as exc:
                say("cannot download {}@{}: {}".format(REPO, ref, exc))
                return TRY_LATER if args.unattended else 1
        try:
            version = vet(staged)
        except (OSError, SyntaxError, ValueError) as exc:
            say("refusing source: {}".format(exc))
            return 1
        say("version: " + version)
        if args.unattended:
            return unattended(staged, version, prefix, args.state_dir, args.unattended)
        found = detect(staged, args.state_dir)
        if found["ambiguous"] and not args.no_automation and (args.managed or not found["checkouts"]):
            say("cannot tell which state directory the existing automation uses. Its commands name:")
            for directory, places in found["ambiguous"]:
                say("  {} ({})".format(directory, ", ".join(sorted(set(places)))))
            say("Nothing was changed. Rerun with --state-dir PATH for the one to keep, or remove an entry left by an older install.")
            return 1
        say("existing automation: scheduler={scheduler} hooks={hooks} memories={memories} (state {state_dir})".format(**found))
        if found["assumed"]:
            say("note: no hook names the state directory of the scheduled task; if it was installed with another one, "
                "rerun with --state-dir PATH.")
        for checkout in sorted(found["checkouts"]):
            say("note: automation runs from the checkout {}; update it with `git pull` there.".format(checkout))
        if found["checkouts"] and not args.managed:
            say("left the checkout install as is; pass --managed to move automation to a managed install")
            return 0
        manager = None if args.managed else tool_manager()
        if args.dry_run:
            if manager:
                say("would upgrade the {} tool from this source".format(manager))
            else:
                say("would install into {} and write launchers to {}".format(prefix / "current", bin_dir(prefix)))
            if not args.no_automation and (found["scheduler"] or found["hooks"] or found["memories"]):
                entry = [sys.executable, str(staged / "agent-session-sync.py")]
                say("would refresh automation; preview:")
                subprocess.call(automation_command(entry, found, dry_run=True))
            return 0
        if manager == "uv":
            subprocess.run(["uv", "tool", "install", "--force", "--reinstall", str(staged)], check=True)
            entry = [shutil.which("agent-session-sync") or "agent-session-sync"]
        elif manager == "pipx":
            subprocess.run(["pipx", "install", "--force", str(staged)], check=True)
            entry = [shutil.which("agent-session-sync") or "agent-session-sync"]
        else:
            problem = problem_starting(staged)
            if problem:
                say("the new version does not start here ({}); nothing was changed".format(problem))
                return 1
            chosen = "" if args.source else pin(staged, args.ref)
            with exclusive(found["state_dir"]):
                current = swap(staged, prefix)
                commit(prefix)
            if chosen:
                say("It stays at {} until you run `agent-session-sync update`.".format(chosen))
            for path in launchers(current, bin_dir(prefix)):
                say("launcher: " + str(path))
            if str(bin_dir(prefix)) not in os.environ.get("PATH", "").split(os.pathsep):
                say("note: add {} to PATH to run agent-session-sync directly".format(bin_dir(prefix)))
            entry = [sys.executable, str(current / "agent-session-sync.py")]
        if not args.no_automation and (found["scheduler"] or found["hooks"] or found["memories"]):
            say("refreshing automation...")
            status = subprocess.call(automation_command(entry, found, dry_run=False))
            if status:
                say("automation refresh failed; the previous automation is unchanged where it could not be rewritten")
                return status
        elif not (found["scheduler"] or found["hooks"] or found["memories"]):
            say("no automation found; enable it with `agent-session-sync install`")
        say("agent-session-sync {} is installed.".format(version))
        return 0
    except Later as exc:
        say(str(exc))
        return TRY_LATER if args.unattended else 1
    except (subprocess.CalledProcessError, OSError) as exc:
        say("install step failed: {}".format(exc))
        return 1
    finally:
        if staged.exists():
            shutil.rmtree(str(staged), ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
