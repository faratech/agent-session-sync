"""Updates from this project's releases on GitHub: `update`, and the daily check of an installed sync.

A scheduled or hook-started sync looks for a newer release once a day, after everything else it does,
and runs that release's own installer. Only a copy the installer manages is updated this way: a checkout
is the developer's, and uv and pipx keep their own. "auto_update": false in the configuration turns it off,
and a version chosen with --ref stays until another one is installed.
"""
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import __version__
from .io import SyncError, atomic_write, json_bytes

REPO = "faratech/agent-session-sync"
API = "https://api.github.com/repos/" + REPO
STATE = "self-update.json"
PINNED = "pinned"  # in the installed copy, whatever replaces it: the ref the user chose it by (see install.py)
CHECK_SECONDS = 86400
RETRY_SECONDS = 3600  # after a check that got no answer: this machine may be offline
INSTALL_SECONDS = 3600  # longer than every step of the installer together
DOWNLOAD_BYTES = 1 << 24
TRY_LATER = 75  # see install.py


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


@contextlib.contextmanager
def installer(ref, timeout=60):
    """The published installer at one commit: (its command line so far, the commit ref names)."""
    import urllib.parse
    try:
        sha = ref if re.fullmatch(r"[0-9a-f]{40}", ref) else json.loads(
            fetch("{}/commits/{}".format(API, urllib.parse.quote(ref, safe="/")), timeout).decode("utf-8"))["sha"]
        source = fetch("https://raw.githubusercontent.com/{}/{}/install.py".format(REPO, sha), timeout)
        compile(source, "install.py", "exec")
    except (OSError, ValueError, KeyError, TypeError, SyntaxError) as exc:
        raise SyncError("cannot fetch the installer for {}: {}".format(ref, exc))
    if b'"""agent-session-sync installer' not in source:
        raise SyncError("the fetched installer is not this project's installer")
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "install.py"
        path.write_bytes(source)
        yield [console_python(), str(path), "--ref", sha], sha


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
