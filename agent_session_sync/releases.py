"""Updates from this project's releases on GitHub: `update`, and the daily check of an installed sync.

A scheduled or hook-started sync looks for a newer release once a day, after everything else it does,
and runs that release's own installer, if the maintainer's signature covers it: see manifest(). Only a copy
the installer manages is updated this way: a checkout is the developer's, and uv and pipx keep their own.
"auto_update": false in the configuration turns it off, and a version chosen with --ref stays until another
one is installed.
"""
import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

from . import __version__
from .io import SyncError, atomic_write, json_bytes

REPO = "faratech/agent-session-sync"
API = "https://api.github.com/repos/" + REPO
DOWNLOADS = "https://github.com/" + REPO + "/releases/download"
STATE = "self-update.json"
PINNED = "pinned"  # in the installed copy, whatever replaces it: the ref the user chose it by (see install.py)
CHECK_SECONDS = 86400
RETRY_SECONDS = 3600  # after a check that got no answer: this machine may be offline
INSTALL_SECONDS = 3600  # longer than every step of the installer together
DOWNLOAD_BYTES = 1 << 24
TRY_LATER = 75  # see install.py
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


class Unsigned(SyncError):
    """A download that is not a release of this project."""


def number(version):
    """2.4.1 or v2.4.1 as a tuple that compares; None for anything else, such as a prerelease."""
    match = re.fullmatch(r"v?(\d{1,9})\.(\d{1,9})\.(\d{1,9})", version, re.A) if isinstance(version, str) else None
    return tuple(map(int, match.groups())) if match else None


def newer(release, than=__version__):
    """Whether a release is above a version, which can be one made before a release (2.4.1rc1). As in install.py."""
    known, other = number(release), re.match(r"(\d{1,9}\.\d{1,9}\.\d{1,9})(.*)", than, re.A | re.S)
    return bool(known and other) and (known > number(other.group(1)) or known == number(other.group(1)) and other.group(2) != "")


def fetch(url, timeout):
    """timeout is for each answer of the server; all of them get ten times that."""
    import http.client
    import urllib.request
    request = urllib.request.Request(url, headers={"User-Agent": "agent-session-sync-updater"})
    data, end = bytearray(), time.monotonic() + 10 * timeout
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            while True:
                piece = response.read1(1 << 16)
                if not piece:
                    break
                data += piece
                if len(data) > DOWNLOAD_BYTES or time.monotonic() > end:
                    raise OSError("the answer is too large or too slow")
            if getattr(response, "length", None):
                raise OSError("the answer was cut off")
    except http.client.HTTPException as exc:
        raise OSError("{}: {}".format(type(exc).__name__, exc))
    return bytes(data)


def latest(timeout=60):
    """The newest published release: (its version, its tag)."""
    try:
        release = json.loads(fetch(API + "/releases/latest", timeout).decode("utf-8"))
        found = number(release["tag_name"])
        if not found or release.get("draft") or release.get("prerelease"):
            raise ValueError("unexpected release {!r}".format(release["tag_name"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SyncError("cannot look up the newest release: {}".format(exc))
    return ".".join(map(str, found)), release["tag_name"]


# KEYS, signed() and manifest() are also in install.py, which has to work alone.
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


@contextlib.contextmanager
def installer(ref, timeout=60, unsigned=False):
    """The published installer of a signed release, or with unsigned at any ref: (its command line so far, the commit ref names)."""
    try:
        expected = None if unsigned else manifest(ref, timeout)["install.py"]
        sha = ref if re.fullmatch(r"[0-9a-f]{40}", ref) else json.loads(
            fetch("{}/commits/{}".format(API, urllib.parse.quote(ref, safe="/")), timeout).decode("utf-8"))["sha"]
        source = fetch("https://raw.githubusercontent.com/{}/{}/install.py".format(REPO, sha), timeout)
        if not unsigned and hashlib.sha256(source).hexdigest() != expected:
            raise Unsigned("the installer of {} is not the one that was signed".format(ref))
        compile(source, "install.py", "exec")
    except (OSError, ValueError, KeyError, TypeError, SyntaxError) as exc:
        raise SyncError("cannot fetch the installer for {}: {}".format(ref, exc))
    if b'"""agent-session-sync installer' not in source:
        raise SyncError("the fetched installer is not this project's installer")
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "install.py"
        path.write_bytes(source)
        # The tag of a release, so that the installer takes no other one. Those before 2.5.0 check nothing and do not know --unsigned.
        yield [console_python(), str(path), "--ref", sha if unsigned else ref] + ["--unsigned"] * (unsigned and b'"--unsigned"' in source), sha


def console_python():
    """This interpreter. The scheduled task on Windows runs pythonw.exe, which has no output, and the
    installer names the interpreter that runs it in the launchers and hooks."""
    path = Path(sys.executable)
    if os.name == "nt" and path.name.lower() == "pythonw.exe" and path.with_name("python.exe").is_file():
        return str(path.with_name("python.exe"))
    return sys.executable


def captured(command, **options):
    """Run it without a window; its output and errors together as text."""
    return subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **options)


def installed_version(prefix):
    try:
        text = (Path(prefix) / "current/agent_session_sync/__init__.py").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return ""
    match = re.search(r'__version__ = "([^"]+)"', text)
    return match.group(1) if match else ""


def read_state(directory):
    """What the last check left: next (when to check again), checked, release, error."""
    try:
        state = json.loads((Path(directory) / STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        state = {}
    state = state if isinstance(state, dict) else {}
    found = {name: state.get(name) if type(state.get(name)) in (int, float) and abs(state[name]) < 1e12 else 0 for name in ("next", "checked")}
    found.update({name: state.get(name) if isinstance(state.get(name), str) else "" for name in ("release", "error")})
    return found


def pinned(prefix):
    """The ref this copy was chosen by; "" for one that follows the releases."""
    try:
        return (prefix / "current" / PINNED).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return ""


def kept_current(directory, managed_prefix):
    """The install that the scheduled and hook-started syncs of this state directory update, or None.
    They read automation-config.json, whatever configuration this process has."""
    try:
        config = json.loads((directory / "automation-config.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return None
    prefix = managed_prefix()
    if not isinstance(config, dict) or config.get("auto_update") is False or prefix is None or pinned(prefix) or not os.access(str(prefix), os.W_OK):
        return None
    return prefix


def self_update(directory, managed_prefix):
    """Install a newer release when a check is due. Runs last in a sync, without its lock. Nothing is
    raised, and only an update that was made or that failed is reported: being offline is normal.
    managed_prefix: a function, see cli."""
    now, state = time.time(), read_state(directory)
    if now < state["next"] <= now + CHECK_SECONDS:
        return
    prefix = kept_current(directory, managed_prefix)
    if prefix is None:
        return

    def save(**changes):
        state.update(changes)
        if (directory / "automation-config.json").is_file():  # else it was purged meanwhile
            atomic_write(directory / STATE, json_bytes(state), replace=True)
    try:
        save(next=now + CHECK_SECONDS)  # first, so that another sync does not check as well
    except (OSError, SyncError):
        return
    try:
        try:
            version, tag = latest(20)
        except SyncError as exc:
            return save(next=now + RETRY_SECONDS, error=str(exc))
        save(checked=now, release=version, error="")
        if not newer(version):
            return
        try:
            with installer(tag, 20) as (command, _):
                # In the state directory: the one this sync started in can be gone, or a project's.
                process = captured(command + ["--unattended", __version__, "--prefix", str(prefix), "--state-dir", str(directory)],
                                   cwd=str(directory), timeout=INSTALL_SECONDS)
        except Unsigned as exc:  # not for the next hour, and not silently
            save(error="update to {}: refused: {}".format(version, exc))
            return print("agent-session-sync: " + state["error"], file=sys.stderr)
        except (SyncError, OSError) as exc:
            return save(next=now + RETRY_SECONDS, error=str(exc))
        except subprocess.TimeoutExpired:
            return save(error="update to {}: the installer did not finish".format(version))
        finally:  # an installer that was killed between its two renames
            if (prefix / "previous").is_dir() and not (prefix / "current").exists():
                os.replace(str(prefix / "previous"), str(prefix / "current"))
        found = installed_version(prefix)
        done = found == version
        said = [line for line in process.stdout.splitlines() if line.strip()] or ["exit status {}".format(process.returncode)]
        if done:
            print("agent-session-sync: updated itself from {} to {}".format(__version__, version), file=sys.stderr)
        if process.returncode == TRY_LATER:
            save(next=now + RETRY_SECONDS, error=said[-1].strip())
        elif process.returncode or found == __version__ and not pinned(prefix):
            save(error="update to {}: {}".format(version, said[-1].strip()))
            print("agent-session-sync: " + "\n  ".join([state["error"]] + said[-6:-1]), file=sys.stderr)
    except Exception as exc:  # the sync itself is done, and its result stands
        print("agent-session-sync: update: {}".format(exc), file=sys.stderr)


def status(directory, managed_prefix):
    """How this copy is kept up to date, for doctor."""
    state, prefix = read_state(directory), managed_prefix()
    automatic, failed = kept_current(directory, managed_prefix) is not None, re.match(r"update to ([\d.]+): ", state["error"])
    if not automatic or failed and not newer(failed.group(1)):
        state["error"] = ""  # nothing will try again, or it was installed by hand
    return {"installed": __version__, "automatic": automatic, "automation": (directory / "automation-config.json").is_file(),
            "pinned": (pinned(prefix) if prefix else "") or None, "release": state["release"] or None, "checked_at": state["checked"] or None,
            "newer": newer(state["release"]), "error": state["error"] or None}


def describe(report):
    how = "automatic, after a scheduled or hook-started sync" if report["automatic"] else "with `agent-session-sync update`"
    if not report["automation"]:
        how += " (no automation uses this state directory)"
    if report["pinned"]:
        how = "stays at {} until `agent-session-sync update`".format(report["pinned"])
    if report["checked_at"]:
        how += ", checked " + time.strftime("%Y-%m-%d %H:%M", time.localtime(report["checked_at"]))
    if report["newer"]:
        how += ", {} is available".format(report["release"])
    return "updates: {} | {}{}".format(report["installed"], how, " | last error: " + report["error"] if report["error"] else "")
