"""Codex's own app server, run for a moment to have Codex list or delete threads.

`codex resume` shows only the threads in Codex's database, and Codex adds a rollout it did not write
itself only when it reads that thread: until then an import stays out of the list. Reading it through
the app server (`codex app-server`, one JSON message per line) needs no credentials, network or model
and does not change the rollout. This tool itself never writes to Codex's databases.
"""
import contextlib
import json
import os
import queue
import re
import signal
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

from . import __version__
from .io import SyncError, loads

CALL_SECONDS = 20  # for one answer, the server's start included
CLOSE_SECONDS = 5  # for the server to end once its input has
LIST_SECONDS = 45  # for one round of listing
LIST_BATCH = 200  # threads per round; the rest follow with the next one
LIST_INTERVAL_SECONDS = 3600  # between looking up every import, and after a server that failed
LIST_AGAIN_SECONDS = 1800  # between two revisions of a conversation that goes on
LIST_PAUSE_SECONDS = 300  # after its last change, a conversation has paused
LIST_TRIES = 3  # a day, for a thread that stays missing
ANSWER_BYTES = 1 << 20  # longer lines are no answer to what is asked here


def database_folder(home, system="/etc/codex"):
    """Where Codex keeps its databases: sqlite_home in its configuration, else CODEX_SQLITE_HOME, else
    its home. None when the configuration cannot be read."""
    for path in (Path(system) / "managed_config.toml", home / "config.toml", Path(system) / "config.toml"):
        try:
            text = path.read_bytes().decode("utf-8-sig")
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError):
            return None
        # A multi-line string can hold anything, such as a line that looks like a setting or a table.
        text = re.sub(r'''"""((?:[^\\]|\\.)*?)"""|\'\'\'(.*?)\'\'\'''', lambda m: json.dumps(m.group(1) or m.group(2) or ""), text, flags=re.S)
        top = re.split(r"^[ \t]*\[", text, maxsplit=1, flags=re.M)[0]
        setting = re.search(r"""^[ \t]*["']?sqlite_home["']?[ \t]*=[ \t]*(.*)$""", top, re.M)
        if setting:
            value = re.match(r"""("(?:[^"\\]|\\.)*")|'([^']*)'""", setting.group(1))
            try:
                folder = json.loads(value.group(1)) if value.group(1) else value.group(2)
            except (AttributeError, ValueError):
                return None
            return home / os.path.expanduser(folder)
    return home / os.path.expanduser((os.environ.get("CODEX_SQLITE_HOME") or "").strip())


def newest_database(home, pattern):
    """The database of the newest layout Codex keeps (state_5.sqlite), or None."""
    folder = database_folder(home)
    found = sorted(folder.glob(pattern) if folder else (), key=lambda p: int(re.sub(r"\D", "", p.stem) or 0))
    return found[-1] if found else None


def environment(executable, home):
    """For a process of Codex on this home. `codex` can be a script that needs `node`, which is often
    beside it, or in a folder that cron's PATH does not have."""
    path = [os.path.dirname(executable), os.environ.get("PATH", "")] + ([] if os.name == "nt" else ["/usr/local/bin", "/opt/homebrew/bin"])
    return dict(os.environ, CODEX_HOME=str(home), PATH=os.pathsep.join(filter(None, path)))


class Refused(SyncError):
    """Codex answered with an error; the server goes on."""


class AppServer:
    def __init__(self, executable, home):
        # Plugins off: with them the server contacts the network as soon as it starts.
        self.process = subprocess.Popen(
            [executable, "--disable", "plugins", "app-server"], cwd=str(home), env=environment(executable, home),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), start_new_session=os.name != "nt")
        self.answers, self.serial, self.reader = queue.Queue(), 0, None
        try:
            reader = threading.Thread(target=self.read, daemon=True)
            reader.start()
            self.reader = reader
            self.call("initialize", {"clientInfo": {"name": "agent-session-sync", "version": __version__}})
            self.send({"method": "initialized"})
        except BaseException:
            self.close()
            raise

    def read(self):
        """Queue what may be an answer. Notifications have no id, the server's own requests a method."""
        try:
            for line in iter(lambda: self.process.stdout.readline(ANSWER_BYTES), b""):
                try:
                    message = loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(message, dict) and "id" in message and "method" not in message:
                    self.answers.put(message)
        except (OSError, ValueError):
            pass
        self.answers.put(None)

    def send(self, message):
        try:
            self.process.stdin.write(json.dumps(message).encode("ascii") + b"\n")
            self.process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise SyncError("codex app-server ended: {}".format(exc))

    def call(self, method, params):
        self.serial += 1
        self.send({"id": self.serial, "method": method, "params": params})
        end = time.monotonic() + CALL_SECONDS
        while time.monotonic() < end:
            try:
                message = self.answers.get(timeout=max(0, end - time.monotonic()))
            except queue.Empty:
                break
            if message is None:
                self.answers.put(None)  # for the next call
                raise SyncError("codex app-server ended before it answered " + method)
            if message["id"] != self.serial:
                continue
            if "result" not in message:
                raise Refused("codex app-server refused {}: {}".format(method, message.get("error")))
            return message["result"]
        raise SyncError("codex app-server did not answer {} in {} s".format(method, CALL_SECONDS))

    def kill(self):
        """`codex` can be a script that starts the real program, which a kill of the script would leave."""
        if os.name == "nt":
            taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
            try:
                subprocess.run([taskkill, "/T", "/F", "/PID", str(self.process.pid)], stdin=subprocess.DEVNULL, timeout=CALL_SECONDS,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
            except (OSError, subprocess.SubprocessError):
                pass
        else:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)  # it leads its own group
            except OSError:
                pass
        self.process.kill()

    def close(self):
        """End the server: it stops when its input does."""
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(CLOSE_SECONDS)
        except subprocess.TimeoutExpired:
            self.kill()
            self.process.wait()
        if self.reader is not None:
            self.reader.join(CLOSE_SECONDS)
            if self.reader.is_alive():  # a script that ended before the program it had started
                self.kill()
                self.reader.join(CLOSE_SECONDS)
        if self.reader is None or not self.reader.is_alive():
            self.process.stdout.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def listed_threads(home):
    """The threads Codex lists. None when its database cannot tell; a home Codex has not used yet has
    none, and its first start lists every rollout by itself."""
    database = newest_database(home, "state_*.sqlite")
    if database is None:
        return None
    try:
        with contextlib.closing(sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            return {row[0] for row in db.execute("SELECT id FROM threads")}
    except (sqlite3.Error, OSError, ValueError):
        return None


def list_threads(executable, home, native_ids):
    """Have Codex read these threads, which adds them to its list: ({thread id: whether it answered}
    for those it was asked about, whether the server works)."""
    asked, end = {}, time.monotonic() + LIST_SECONDS
    try:
        with AppServer(executable, home) as server:
            for native_id in native_ids:
                if time.monotonic() >= end:
                    break
                asked[native_id] = False
                try:
                    server.call("thread/read", {"threadId": native_id, "includeTurns": False})
                    asked[native_id] = True
                except Refused:
                    continue
    except (SyncError, OSError, RuntimeError, subprocess.SubprocessError):  # RuntimeError: no thread to be had
        return asked, False
    return asked, True


def delete_thread(servers, executable, home, native_id, still):
    """Whether Codex deleted the thread through a server that is started once per home and kept in
    servers for the next delete (the caller closes them). None: use `codex delete` instead.
    still: called after the server has started, which takes a while; without it nothing is deleted."""
    key = str(home)
    try:
        if key not in servers:
            servers[key] = None
            servers[key] = AppServer(executable, home)
        if servers[key] is None:
            return None
        if not still():
            return False
        servers[key].call("thread/delete", {"threadId": native_id})
        return True
    except Refused as exc:
        return False if "active writer" in str(exc) else None  # it is open somewhere
    except (SyncError, OSError, RuntimeError):
        if servers[key] is not None:
            servers[key].close()
            servers[key] = None
        return None


def list_imports(directory, adapters, config, imports, complete):
    """Have Codex list the imports a command's syncs made or found complete (Engine.codex_imports).
    Only those are listed: the current revision of the conversations that sync hands off, and none
    that it has since left out. Runs last and without the sync lock, because Codex takes a while.
    complete: its syncs covered everything. Returns whether Codex was started."""
    started = False
    if config.get("list_codex_imports") is not False:
        for endpoint, found in imports.items():
            try:
                started = list_home(directory, adapters[endpoint], found, complete) or started
            except Exception:  # the imports are there all the same, and a later sync tries again
                continue
    return started


def list_home(directory, adapter, found, complete):
    """Each revision of a conversation is a new thread, and prune removes the one before it only after
    an hour. So that a conversation still going on does not fill the list, its next revision is
    listed when it pauses, or after half an hour.

    Kept between syncs: waiting, {thread id: (source, its last change)} of imports to list later;
    listed, when a source was last listed; tries, how often Codex was asked about a thread today;
    checked, when every import was last looked up; and until, before which Codex is not started: another
    process is listing, or the last start failed."""
    home, now, today = adapter.home.expanduser().resolve(), time.time(), int(time.time() // 86400)

    def due(state):  # hooks alone never sync everything: each looks up what it found
        return not 0 <= now - state["checked"] < LIST_INTERVAL_SECONDS
    with listing_state(directory, adapter.endpoint) as state:
        if not state["waiting"] and not due(state) and not any(entry["written"] for entry in found.values()):
            return False
    listed_now = listed_threads(home)  # while the index is not locked, since this can wait
    with listing_state(directory, adapter.endpoint) as state:
        whole, before = complete and due(state), {i: tuple(entry) for i, entry in state["waiting"].items()}
        # Only a source's newest revision is listed, whichever sync comes first. One the user asked for
        # is listed too (its source is then ""), and takes the place of older ones as well.
        newest = {}
        for source, updated in list(before.values()) + [(entry["source"], entry["updated"]) for entry in found.values()]:
            newest[source] = max(updated, newest.get(source, updated))
        current = {entry["source"]: entry["id"] for entry in found.values() if entry["updated"] == newest[entry["source"]]}
        known = {i: (source, updated) for i, (source, updated) in before.items()
                 if not source or updated == newest[source] and current.get(source, i) == i}
        known.update({entry["id"]: ("" if entry["asked"] else entry["source"], entry["updated"]) for entry in found.values()
                      if (due(state) or entry["written"] or entry["id"] in before)
                      and (entry["asked"] or entry["updated"] == newest[entry["source"]])})
        if listed_now is None:
            if newest_database(home, "state_*.sqlite") is not None:  # it is busy
                state["waiting"] = known
            return False
        missing = [i for i in known if i not in listed_now]
        tries = {i: n for i, n in state["tries"].items() if i in missing or i not in known} if state["day"] == today else {}
        waiting = {i: known[i] for i in missing if tries.get(i, 0) < LIST_TRIES}
        listed = {source: at for source, at in state["listed"].items() if 0 <= now - at < LIST_AGAIN_SECONDS}
        batch = [] if now < state["until"] <= now + LIST_INTERVAL_SECONDS else sorted(
            (i for i, (source, updated) in waiting.items() if source not in listed or now - updated >= LIST_PAUSE_SECONDS),
            key=lambda i: (tries.get(i, 0), -waiting[i][1]))[:LIST_BATCH]
        state.update(day=today, tries=tries, waiting=waiting, listed=listed)
        if whole:
            state["checked"] = now
        if batch:
            state["until"] = now + LIST_SECONDS + 4 * CALL_SECONDS
    if not batch:
        return False
    asked, works = list_threads(adapter.installation.executable, home, batch)
    with listing_state(directory, adapter.endpoint) as state:
        for native_id, answered in asked.items():
            state["tries"][native_id] = state["tries"].get(native_id, 0) + 1
            if answered or state["tries"][native_id] >= LIST_TRIES:
                state["waiting"].pop(native_id, None)
            if answered and waiting[native_id][0]:
                state["listed"][waiting[native_id][0]] = now
        state["until"] = 0 if works else now + LIST_INTERVAL_SECONDS
    return True


@contextlib.contextmanager
def listing_state(directory, endpoint):
    """What list_home keeps in the index, to be changed in one transaction. It is written only when it
    did change, and an index that is gone (uninstall --purge) is not made again."""
    def table(value, check):
        return {k: v for k, v in value.items() if check(v)} if isinstance(value, dict) else {}

    def number(value):
        return type(value) in (int, float) and abs(value) < 1e12
    key, index = "codex_listing:" + endpoint, (Path(directory).absolute() / "sessions.sqlite3").as_uri() + "?mode=rw"
    with contextlib.closing(sqlite3.connect(index, uri=True, timeout=5, isolation_level=None)) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        try:
            stored = json.loads(row[0]) if row else {}
        except (ValueError, TypeError, RecursionError):
            stored = {}
        stored = stored if isinstance(stored, dict) else {}
        state = {name: stored.get(name) if number(stored.get(name)) else 0 for name in ("checked", "until", "day")}
        state.update(tries=table(stored.get("tries"), number), listed=table(stored.get("listed"), number), waiting=table(
            stored.get("waiting"), lambda v: isinstance(v, list) and len(v) == 2 and isinstance(v[0], str) and number(v[1])))
        yield state
        value = json.dumps(state)
        if not row or value != row[0]:
            db.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", (key, value))
        db.execute("COMMIT")
