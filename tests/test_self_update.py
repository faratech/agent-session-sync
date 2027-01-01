"""An installed copy that updates itself from the releases on GitHub."""
import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import contextlib
import hashlib
import importlib.util
import inspect
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import signing
from test_installer import FAKE_CRONTAB, ROOT, InPlace, installer
from agent_session_sync import releases

# Stands in for GitHub in every process of a test: it serves the files in $FAKE_GITHUB and logs each request.
FAKE_GITHUB = """
import io, os, urllib.error, urllib.request
def urlopen(request, timeout=None):
    root, name = os.environ["FAKE_GITHUB"], request.full_url.split("://", 1)[1].replace("/", "_")
    with open(os.path.join(root, "requests"), "a") as log:
        log.write(name + chr(10))
    if not os.path.exists(os.path.join(root, name)):
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)
    with open(os.path.join(root, name), "rb") as stream:
        answer = io.BytesIO(stream.read())
    answer.headers = {}
    return answer
urllib.request.urlopen = urlopen
"""


@unittest.skipIf(os.name == "nt", "exercises cron and a stand-in for GitHub")
class SelfUpdateTests(InPlace):
    def setUp(self):
        super().setUp()
        self.site = self.base / "github"
        self.site.mkdir()
        self.env["FAKE_GITHUB"] = str(self.site)
        with (self.base / "site/sitecustomize.py").open("a") as stream:
            stream.write(FAKE_GITHUB)
        (self.base / "bin/copilot").write_text("#!/bin/sh\necho 'copilot 1.0'\n")  # which cron does not find
        (self.base / "bin/copilot").chmod(0o755)
        self.copilot = self.home / ".copilot/hooks/agent-session-sync.json"
        self.prefix = self.home / ".local/share/agent-session-sync"
        self.custom_install(self.state)
        self.install("--managed")
        self.version = installer.vet(ROOT)
        self.script = self.base / "install.py"  # as downloaded: no checkout around it
        self.script.write_bytes((ROOT / "install.py").read_bytes())
        signing.trust(self.base)

    def install(self, *extra):
        said = super().install(*extra)
        signing.trust(self.prefix / "current")
        return said

    def commit(self, version):
        return "{:040x}".format(abs(hash(version)))

    def publish(self, version, change=None, tamper=None, **release):
        """Make this checkout the release, with another version and change(its folder). What tamper(its folder)
        does comes after the signature."""
        sha = self.commit(version)
        tree = self.base / "trees" / ("repo-" + sha)
        tree.mkdir(parents=True)
        installer.stage_from(ROOT, tree)
        init = tree / "agent_session_sync/__init__.py"
        init.write_text(init.read_text().replace(self.version, version))
        signing.trust(tree)
        if change:
            change(tree)
        listed = signing.release(version, installer.contents(tree))
        if tamper:
            tamper(tree)
        packed = io.BytesIO()
        with tarfile.open(fileobj=packed, mode="w:gz") as archive:
            archive.add(str(tree), tree.name)
        api = "api.github.com_repos_faratech_agent-session-sync_"
        signed = "github.com_faratech_agent-session-sync_releases_download_v" + version + "_release.json"
        for name, data in ((signed, listed), (signed + ".sig", signing.sign(listed)),
                           (api + "releases_latest", json.dumps(dict({"tag_name": "v" + version}, **release)).encode()),
                           (api + "commits_v" + version, json.dumps({"sha": sha}).encode()),
                           ("raw.githubusercontent.com_faratech_agent-session-sync_{}_install.py".format(sha), (tree / "install.py").read_bytes()),
                           ("codeload.github.com_faratech_agent-session-sync_tar.gz_" + sha, packed.getvalue())):
            (self.site / name).write_bytes(data)

    def requests(self):
        """What was asked of GitHub since the last call."""
        log = self.site / "requests"
        found = log.read_text().splitlines() if log.exists() else []
        if found:
            log.unlink()
        return found

    def cron(self):
        """Run the installed crontab entry the way cron does, with a PATH of its own."""
        line, = [line for line in self.crontab.read_text().splitlines() if not line.startswith("#")]
        result = subprocess.run(["/bin/sh", "-c", line.split(None, 5)[5]], env=self.bare(), cwd=str(self.home), timeout=120)
        log = self.state / "sync.log"
        said = log.read_text() if log.exists() else ""
        log.write_text("")
        return result.returncode, said

    def bare(self):
        bare = self.base / "cron-bin"
        bare.mkdir(exist_ok=True)
        (bare / "crontab").write_text(FAKE_CRONTAB)
        (bare / "crontab").chmod(0o755)
        keep = ("HOME", "CRONTAB_FILE", "PYTHONPATH", "FAKE_GITHUB")
        return dict({name: self.env[name] for name in keep}, PATH=str(bare) + ":/usr/bin:/bin")

    def installed(self):
        return installer.declared_version(self.prefix / "current")

    def due(self):
        path = self.state / "self-update.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), next=0)))

    def everything(self):
        """Every file of the home and the crontab, except the installed copy and what a sync writes."""
        found = {str(p): p.read_bytes() for p in self.home.rglob("*") if p.is_file() and self.prefix not in p.parents}
        return found, self.crontab.read_text(), (self.state / "automation-config.json").read_bytes()

    def doctor(self, *options):
        result = subprocess.run([sys.executable, str(self.prefix / "current/agent-session-sync.py"), "--state-dir", str(self.state), "doctor"] + list(options),
                                env=self.env, stdout=subprocess.PIPE, timeout=60)
        return json.loads(result.stdout.decode())["updates"] if options else result.stdout.decode().splitlines()[-1]

    def test_a_scheduled_sync_installs_a_newer_release_once(self):
        def change(tree):  # a release that would write its automation in another way
            path = tree / "agent_session_sync/legacy.py"
            path.write_text(path.read_text().replace("*/2 * * * *", "*/3 * * * *"))
        self.publish("99.1.0", change)
        # What the user changed since the installation: fewer hooks, another schedule, a proxy.
        settings = self.home / ".claude/settings.json"
        document = json.loads(settings.read_text())
        document["hooks"].popitem()
        settings.write_text(json.dumps(document))
        self.crontab.write_text(self.crontab.read_text().replace("*/2 * * * * ", "*/15 * * * * HTTPS_PROXY=http://proxy:1 "))
        self.assertIn("HTTPS_PROXY", self.crontab.read_text())
        before = self.everything()
        status, said = self.cron()
        self.assertEqual((status, self.installed()), (0, "99.1.0"), said)
        self.assertEqual(said, "agent-session-sync: updated itself from {} to 99.1.0\n".format(self.version))
        self.assertEqual(self.everything(), before)
        self.assertEqual(sorted(p.name for p in self.prefix.iterdir()), ["current"])  # no stage or old copy left
        self.assertEqual(len(self.requests()), 9)
        self.assertEqual(self.cron(), (0, ""))
        self.assertEqual(self.requests(), [])  # not due for a day
        self.due()
        self.assertEqual(self.cron(), (0, ""))
        self.assertEqual(len(self.requests()), 1)
        report = self.doctor("--json")
        self.assertEqual((report["installed"], report["automatic"], report["release"], report["newer"], report["error"]),
                         ("99.1.0", True, "99.1.0", False, None))

    def test_a_release_that_does_not_run_here_is_not_installed(self):
        def crash(tree):
            (tree / "agent_session_sync/cli.py").write_text("raise RuntimeError('broken release')\n")

        def strict(tree):  # starts, but refuses the configuration in use
            path = tree / "agent_session_sync/discovery.py"
            path.write_text(path.read_text().replace(
                "def validate_config(result):\n", "def validate_config(result):\n    if 'retention_days' in result:\n        raise SyncError('no such option')\n"))
        before = self.everything(), (self.prefix / "current").stat().st_ino
        for version, change, reason in (("99.1.0", crash, "broken release"), ("99.2.0", strict, "no such option")):
            with self.subTest(version):
                self.publish(version, change)
                status, said = self.cron()
                self.assertEqual((status, self.installed()), (0, self.version))
                self.assertIn(reason, said)
                self.assertIn("update to {}: ".format(version), said)
                # It was never in place: a hook can start at any moment, and an installer can be killed.
                self.assertEqual((self.everything(), (self.prefix / "current").stat().st_ino), before)
                self.assertEqual(sorted(p.name for p in self.prefix.iterdir()), ["current"])
                self.assertEqual(self.cron(), (0, ""))  # tomorrow again
                self.due()
        self.publish("99.3.0")
        self.assertIn("to 99.3.0", self.cron()[1])

    def test_an_installer_that_is_killed_leaves_a_copy_that_runs(self):
        def killed(tree):
            path = tree / "install.py"
            path.write_text(path.read_text().replace("                os.replace(str(staged), str(current))\n",
                                                     "                os._exit(9)\n"))
            self.assertIn("os._exit(9)", path.read_text())
        self.publish("99.1.0", killed)
        status, said = self.cron()
        self.assertIn("update to 99.1.0: ", said)
        self.assertEqual((status, self.installed()), (0, self.version))
        self.assertEqual(self.cron(), (0, ""))
        self.publish("99.2.0")
        self.due()
        self.assertIn("to 99.2.0", self.cron()[1])

    def test_a_sync_that_fails_is_still_updated(self):
        path = self.prefix / "current/agent_session_sync/engine.py"
        path.write_text(path.read_text().replace("    def sync(self", "    def sync(self, *a, **k):\n        raise SyncError('a bug')\n\n    def sync_(self", 1))
        self.publish("99.1.0")
        status, said = self.cron()
        self.assertEqual((status, self.installed()), (1, "99.1.0"), said)
        self.assertEqual(self.cron(), (0, ""))

    def test_what_is_not_installed_by_itself(self):
        old = "0.0.1"
        for name, publish in (("an older release", lambda: self.publish(old)), ("the same", lambda: self.publish(self.version)),
                              ("a draft", lambda: self.publish("99.1.0", draft=True)), ("a prerelease", lambda: self.publish("99.2.0", prerelease=True)),
                              ("no version", lambda: self.publish("99.3.0", tag_name="nightly")), ("nothing", lambda: self.publish("99.4.0", tag_name=None))):
            with self.subTest(name):
                publish()
                self.assertEqual(self.cron(), (0, ""))
                self.assertEqual((self.installed(), len(self.requests())), (self.version, 1))
                self.due()
        (self.site / "api.github.com_repos_faratech_agent-session-sync_releases_latest").unlink()
        self.assertEqual(self.cron(), (0, ""))  # offline: silent, and tried again in an hour
        state = json.loads((self.state / "self-update.json").read_text())
        self.assertAlmostEqual(state["next"], time.time() + 3600, delta=60)
        self.assertIn("cannot look up", state["error"])

    def test_a_source_that_cannot_be_downloaded_is_tried_again_in_an_hour(self):
        self.publish("99.1.0")
        source, = self.site.glob("codeload*")
        source.write_bytes(source.read_bytes()[:5000])
        self.assertEqual(self.cron(), (0, ""))
        state = json.loads((self.state / "self-update.json").read_text())
        self.assertAlmostEqual(state["next"], time.time() + 3600, delta=60)
        self.assertIn("cannot download", state["error"])
        self.assertIn("cannot download", self.doctor())

    def test_it_can_be_turned_off_and_doctor_knows(self):
        self.publish("99.1.0")
        self.assertIn("| automatic", self.doctor())
        captured = self.state / "automation-config.json"
        config = json.loads(captured.read_text())
        # Only the file that the automation reads counts, for syncs and for doctor.
        own = self.home / ".config/agent-session-sync/config.json"
        own.parent.mkdir(parents=True)
        own.write_text(json.dumps({"auto_update": False}))
        self.assertIn("| automatic", self.doctor())
        own.unlink()
        captured.write_text(json.dumps(dict(config, auto_update=False)))
        self.assertIn("| with `agent-session-sync update`", self.doctor())
        self.assertEqual(self.cron(), (0, ""))
        self.assertEqual((self.requests(), self.installed()), ([], self.version))
        # A later installation without that option leaves it off.
        subprocess.run([sys.executable, str(self.prefix / "current/agent-session-sync.py"), "--state-dir", str(self.state), "install"],
                       env=self.env, stdout=subprocess.DEVNULL, timeout=60, check=True)
        self.assertIs(json.loads(captured.read_text())["auto_update"], False)
        captured.write_text(json.dumps(dict(config, auto_update="no")))
        self.assertIn("auto_update must be a boolean", self.cron()[1])

    def update(self, *options):
        """`update` as the user types it: (exit status, output)."""
        result = subprocess.run([sys.executable, str(self.prefix / "current/agent-session-sync.py"), "update"] + list(options),
                                env=self.env, stdout=subprocess.PIPE, timeout=120)
        return result.returncode, result.stdout.decode()

    def refused(self, reason, by_hand):
        """A scheduled sync, and with by_hand also `update` and the installer, leave the installed copy and say why."""
        before = self.everything(), (self.prefix / "current").stat().st_ino
        latest = json.loads((self.site / "api.github.com_repos_faratech_agent-session-sync_releases_latest").read_text())["tag_name"]
        self.due()
        status, said = self.cron()
        self.assertEqual(status, 0)
        self.assertIn(reason, said)
        self.assertIn("last error: update to " + latest[1:], self.doctor())
        self.assertAlmostEqual(json.loads((self.state / "self-update.json").read_text())["next"], time.time() + 86400, delta=60)
        for command in ([str(self.prefix / "current/agent-session-sync.py"), "update"], [str(self.script)], [str(self.script), "--dry-run"],
                        [str(self.script), "--ref", self.commit(latest[1:])]) if by_hand else ():
            with self.subTest(command=command[1:]):
                result = subprocess.run([sys.executable] + command, env=self.env, cwd=str(self.base), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
                self.assertEqual(result.returncode, 1, result.stdout)
                if "update" in command:
                    self.assertIn(reason, result.stdout.decode())
                else:
                    self.assertRegex(result.stdout.decode(), "refusing faratech/agent-session-sync@")
        self.assertEqual(self.installed(), self.version)
        self.assertEqual((self.everything(), (self.prefix / "current").stat().st_ino), before)
        self.assertEqual(sorted(p.name for p in self.prefix.iterdir()), ["current"])
        self.assertFalse((self.base / "ran").exists(), "downloaded code was run")

    def evil(self, *names):
        """Adds code that leaves a trace when it is run or imported to these files."""
        def change(tree):
            for name in names:
                path = tree / name
                path.parent.mkdir(exist_ok=True)
                text = path.read_text() if path.exists() else ""
                path.write_text(text + "\nopen({!r}, 'w').close()\n".format(str(self.base / "ran")))
        return change

    def test_a_release_changed_after_it_was_signed_is_refused_and_never_run(self):
        self.cron()
        for version, names, reason in (("99.1.0", ["install.py"], "the installer of v99.1.0 is not the one that was signed"),
                                       ("99.2.0", ["agent_session_sync/__init__.py"], "agent_session_sync/__init__.py"),
                                       ("99.3.0", ["agent_session_sync/json.py"], "agent_session_sync/json.py"),
                                       ("99.4.0", ["agent_session_sync/json/__init__.py", "memory-sync.py"], "memory-sync.py")):
            with self.subTest(version):
                self.publish(version, tamper=self.evil(*names))
                # An installer that was not touched refuses the rest itself.
                result = subprocess.run([sys.executable, str(self.script), "--ref", "v" + version], env=self.env, cwd=str(self.base), stdout=subprocess.PIPE, timeout=60)
                self.assertIn("it is not v{} as it was signed: {}".format(version, sorted(names)[0]), result.stdout.decode())
                self.refused(reason, by_hand=version == "99.2.0")

    def test_a_release_without_a_valid_signature_is_refused_and_never_run(self):
        self.cron()
        name = "github.com_faratech_agent-session-sync_releases_download_v{}_release.json"

        def unsigned(version):
            (self.site / (name.format(version) + ".sig")).unlink()

        def other_key(version):
            path = self.site / (name.format(version) + ".sig")
            path.write_bytes(b"%x\n" % (int(path.read_bytes(), 16) ^ 1))

        def replayed(version):  # the files of an earlier release, which was signed
            for end in ("", ".sig"):
                shutil.copy(str(self.site / (name.format("99.1.0") + end)), str(self.site / (name.format(version) + end)))

        def other_project(version):
            data = signing.release(version, installer.contents(self.base / "trees" / ("repo-" + self.commit(version))), "faratech/other")
            (self.site / name.format(version)).write_bytes(data)
            (self.site / (name.format(version) + ".sig")).write_bytes(signing.sign(data))
        self.publish("99.1.0")
        for version, change, reason in (("99.2.0", unsigned, "v99.2.0 is not a signed release"), ("99.3.0", other_key, "the signature of v99.3.0 is not by"),
                                        ("99.4.0", replayed, "what is signed as v99.4.0 is faratech/agent-session-sync 99.1.0"),
                                        ("99.5.0", other_project, "what is signed as v99.5.0 is faratech/other 99.5.0")):
            with self.subTest(version):
                self.publish(version, self.evil("install.py", "agent_session_sync/__init__.py"))
                change(version)
                self.refused(reason, by_hand=version == "99.4.0")

    def test_an_older_signed_release_is_not_passed_off_as_a_newer_one(self):
        self.publish("99.1.0")
        self.publish("99.2.0")
        api = "api.github.com_repos_faratech_agent-session-sync_commits_v"
        shutil.copy(str(self.site / (api + "99.1.0")), str(self.site / (api + "99.2.0")))
        raw = "raw.githubusercontent.com_faratech_agent-session-sync_{}_install.py"
        self.assertEqual((self.site / raw.format(self.commit("99.1.0"))).read_bytes(), (self.site / raw.format(self.commit("99.2.0"))).read_bytes())
        status, said = self.update()
        self.assertEqual((status, self.installed()), (1, self.version), said)
        self.assertIn("refusing faratech/agent-session-sync@v99.2.0: it contains v99.1.0", said)

    def test_what_is_not_a_release_needs_the_word_of_the_user(self):
        self.publish("99.1.0", tamper=lambda tree: (tree / "README.md").write_text("between two releases"))
        api = "api.github.com_repos_faratech_agent-session-sync_commits_"
        shutil.copy(str(self.site / (api + "v99.1.0")), str(self.site / (api + "main")))
        scripts = [str(self.prefix / "current/agent-session-sync.py"), "update"], [str(self.script), "--managed"]
        for script in scripts:
            for options, reason in ((["--ref", "main"], "add --unsigned"), (["--unsigned"], "--unsigned needs --ref")):
                with self.subTest(script=script, options=options):
                    self.requests()
                    result = subprocess.run([sys.executable] + script + options, env=self.env, cwd=str(self.base), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(reason.lower(), result.stdout.decode().lower())
                    self.assertEqual((self.requests(), self.installed()), ([], self.version))
        for script in scripts:
            with self.subTest(script=script):
                result = subprocess.run([sys.executable] + script + ["--ref", "main", "--unsigned"], env=self.env, cwd=str(self.base), stdout=subprocess.PIPE, timeout=120)
                self.assertEqual((result.returncode, self.installed()), (0, "99.1.0"), result.stdout)
                self.assertIn("stays at main", self.doctor())

    def test_a_release_from_before_signatures_can_still_be_chosen(self):
        def old(tree):  # its installer knows nothing of signatures
            path = tree / "install.py"
            path.write_text(path.read_text().replace('"--unsigned"', '"--other"').replace("args.unsigned", "True"))
        self.publish("99.1.0", old)
        (self.site / "github.com_faratech_agent-session-sync_releases_download_v99.1.0_release.json").unlink()
        self.assertEqual((self.update("--ref", "v99.1.0")[0], self.installed()), (1, self.version))
        status, said = self.update("--ref", "v99.1.0", "--unsigned")
        self.assertEqual((status, self.installed()), (0, "99.1.0"), said)

    def test_a_version_the_user_chose_stays(self):
        self.publish("99.1.0")
        self.publish("99.2.0")
        status, said = self.update("--ref", "v99.1.0")
        self.assertIn("It stays at v99.1.0", said)
        self.assertEqual((status, self.installed()), (0, "99.1.0"))
        self.requests()
        self.assertEqual(self.cron(), (0, ""))
        self.assertEqual((self.requests(), self.installed()), ([], "99.1.0"))
        self.assertIn("stays at v99.1.0 until", self.doctor())
        self.assertNotIn("stays at", self.update()[1])
        self.assertEqual(self.installed(), "99.2.0")
        self.assertIn("| automatic", self.doctor())

    def test_a_version_chosen_with_the_installer_stays_as_well(self):
        self.publish("99.1.0")
        self.publish("99.2.0")
        # `update` of 2.4.0 hands on a commit, whether or not its user typed a ref.
        for ref, stays in (("v99.1.0", True), (self.commit("99.1.0"), False)):
            with self.subTest(ref=ref):
                result = subprocess.run([sys.executable, str(self.script), "--ref", ref, "--managed"], env=self.env, cwd=str(self.base),
                                        stdout=subprocess.PIPE, timeout=120)
                self.assertEqual((result.returncode, self.installed()), (0, "99.1.0"), result.stdout)
                self.assertEqual(b"It stays at v99.1.0" in result.stdout, stays)
                self.assertEqual("stays at v99.1.0" in self.doctor(), stays)
                self.assertEqual(self.cron()[1], "" if stays else "agent-session-sync: updated itself from 99.1.0 to 99.2.0\n")

    def test_the_choice_is_installed_together_with_the_version(self):
        """Not after it: an update that waits for the same lock would take the copy for one without it."""
        order = []

        def renamed(old, new):
            order.append((Path(new).name, (Path(old) / "pinned").is_file()))
            return replace(old, new)
        replace = os.replace
        with mock.patch.dict(os.environ, dict(self.env, AGENT_SESSION_SYNC_PIN="v1")), mock.patch.object(installer.os, "replace", renamed), \
                contextlib.redirect_stdout(io.StringIO()):
            staged = self.prefix / ".staging-x"
            staged.mkdir()
            installer.stage_from(ROOT, staged)
            self.assertEqual(installer.pin(staged, "f" * 40), "v1")
            installer.swap(staged, self.prefix)
        self.assertEqual(order, [("previous", False), ("current", True)])

    def test_a_version_made_before_a_release_is_below_it(self):
        self.publish("99.1.0rc1")
        self.assertEqual((self.update("--ref", "v99.1.0rc1")[0], self.installed()), (0, "99.1.0rc1"))
        self.publish("99.0.9")
        self.assertIn("the newest release is 99.0.9", self.update("--check")[1])
        self.publish("99.1.0")
        self.assertIn("99.1.0 is available", self.update("--check")[1])
        self.assertEqual((self.update()[0], self.installed()), (0, "99.1.0"))
        for version, than, expected in (("2.4.1", "2.4.0", True), ("2.4.1", "2.4.1", False), ("2.4.1", "2.4.1rc1", True), ("2.4.0", "2.4.1rc1", False),
                                        ("2.10.0", "2.9.9", True), ("2.4.1", "", False), ("2.4.1", "main", False), ("2.4", "2.3.0", False), ("", "2.4.0", False)):
            with self.subTest(version=version, than=than):
                self.assertEqual((releases.newer(version, than), installer.newer(version, than)), (expected, expected))

    def test_doctor_forgets_a_failure_that_no_longer_matters(self):
        def broken(tree):
            (tree / "agent_session_sync/cli.py").write_text("raise RuntimeError('broken release')\n")
        self.publish("99.1.0", broken)
        self.cron()
        self.assertIn("last error: update to 99.1.0", self.doctor())
        self.publish("99.2.0")
        self.assertEqual(self.update()[0], 0)
        self.assertNotIn("last error", self.doctor())
        captured = self.state / "automation-config.json"
        self.assertNotIn("no automation", self.doctor())
        captured.rename(self.base / "elsewhere")
        self.assertIn("no automation uses this state directory", self.doctor())

    def test_every_other_installation_ends_that(self):
        self.publish("99.2.0")
        self.publish("99.1.0")
        for name, other in (("the installer", lambda: self.install("--managed")),
                            ("a version above the newest release", lambda: self.update())):
            with self.subTest(name):
                self.update("--ref", "v99.2.0")
                self.assertIn("stays at", self.doctor())
                other()
                self.assertIn("| automatic", self.doctor())

    def test_only_what_was_installed_counts_not_the_exit_status(self):
        self.publish("99.1.0")
        settings = self.home / ".claude/settings.json"
        valid = settings.read_text()
        settings.write_text("{")  # the program is replaced, and then its automation cannot be
        self.assertEqual((self.update("--ref", "v99.1.0")[0], self.installed()), (1, "99.1.0"))
        self.assertIn("stays at v99.1.0", self.doctor())
        self.publish("99.2.0")
        self.assertEqual((self.update()[0], self.installed()), (1, "99.2.0"))
        self.assertIn("| automatic", self.doctor())
        settings.write_text(valid)
        # The automation of a checkout: the installer changes nothing, and says so with status 0.
        checkout = self.base / "checkout"
        (checkout / ".git").mkdir(parents=True)
        (checkout / ".git/config").write_text("url = https://github.com/faratech/agent-session-sync.git")
        self.crontab.write_text(self.crontab.read_text().replace(str(self.prefix / "current"), str(checkout)))
        status, said = self.update("--ref", "v99.1.0")
        self.assertIn("left the checkout install as is", said)
        self.assertNotIn("stays at", said)
        self.assertEqual((status, self.installed()), (0, "99.2.0"))
        self.assertIn("| automatic", self.doctor())

    def test_an_update_that_is_under_way_does_not_replace_what_the_user_chose(self):
        command = [sys.executable, str(ROOT / "install.py"), "--source", str(ROOT), "--prefix", str(self.prefix), "--state-dir", str(self.state)]
        init = self.prefix / "current/agent_session_sync/__init__.py"
        for version, pin, asked, replaced in (("0.0.2", False, "0.0.1", False), ("0.0.1", True, "0.0.1", False), ("0.0.1", False, "0.0.1", True)):
            with self.subTest(version=version, pin=pin):
                init.write_text(init.read_text().replace(self.installed(), version))
                if pin:
                    (self.prefix / "current/pinned").write_text("v0.0.1")
                result = subprocess.run(command + ["--unattended", asked], env=self.env, cwd=str(self.base), stdout=subprocess.PIPE, timeout=60)
                self.assertEqual((result.returncode, self.installed()), (0, self.version if replaced else version))
                self.assertEqual(b"was installed meanwhile" in result.stdout, not replaced)
                if pin:
                    (self.prefix / "current/pinned").unlink()

    def test_a_manual_update_where_cron_is_closed_to_the_user(self):
        self.publish("99.1.0")
        (self.base / "bin/crontab").write_text("#!/bin/sh\necho 'You are not allowed to use this program (crontab)' >&2; exit 1\n")
        settings = self.home / ".claude/settings.json"
        document = json.loads(settings.read_text())
        document["hooks"].popitem()
        settings.write_text(json.dumps(document))
        status, said = self.update()
        self.assertEqual((status, self.installed()), (0, "99.1.0"), said)
        self.assertIn("not allowed", said)
        self.assertGreater(len(self.commands()), sum(len(g["hooks"]) for groups in document["hooks"].values() for g in groups))  # renewed

    def test_only_a_newer_version_replaces_an_installed_copy(self):
        command = [sys.executable, str(ROOT / "install.py"), "--source", str(ROOT), "--unattended", self.version, "--state-dir", str(self.state), "--prefix"]
        for prefix, status, text in ((self.prefix, 0, "is not newer"), (self.base / "empty", 1, "not an installed copy")):
            result = subprocess.run(command + [str(prefix)], env=self.env, cwd=str(self.base), stdout=subprocess.PIPE, timeout=60)
            self.assertEqual(result.returncode, status)
            self.assertIn(text, result.stdout.decode())
        for pair, expected in ((("2.10.0", "2.9.9"), True), (("2.4.1", "2.4.1"), False), (("2.4", "2.3.0"), False), (("3.0.0rc1", "2.4.1"), False)):
            self.assertEqual(installer.newer(*pair), expected)

    def test_it_waits_for_a_running_sync_and_does_not_undo_an_uninstall(self):
        holder = subprocess.Popen([sys.executable, "-c", "import sys, time; sys.path.insert(0, sys.argv[1]);"
                                   "from agent_session_sync.store import single_flight;\nwith single_flight(sys.argv[2]):\n"
                                   "    print('held', flush=True); sys.stdin.read()", str(ROOT), str(self.state)],
                                  env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(holder.stdout.close)
        holder.stdout.readline()
        self.publish("99.1.0")
        update = subprocess.Popen([sys.executable, str(self.script), "--ref", "v99.1.0", "--unattended", self.version, "--prefix", str(self.prefix),
                                   "--state-dir", str(self.state)], env=self.env, cwd=str(self.base), stdout=subprocess.DEVNULL)
        with self.assertRaises(subprocess.TimeoutExpired):
            update.wait(3)
        self.assertEqual(self.installed(), self.version)
        uninstall = subprocess.Popen([sys.executable, str(ROOT / "agent-session-sync.py"), "--state-dir", str(self.state), "uninstall"], env=self.env,
                                     cwd=str(self.base), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with self.assertRaises(subprocess.TimeoutExpired):
            uninstall.wait(1)
        holder.communicate()
        self.assertEqual((update.wait(60), uninstall.wait(60)), (0, 0))
        self.assertEqual(self.installed(), "99.1.0")
        self.assertFalse(self.crontab.exists())
        self.assertNotIn("agent-session-sync", (self.home / ".claude/settings.json").read_text())


class SignatureTests(unittest.TestCase):
    TEXT = b"agent-session-sync signature test\n"
    # Made with the private key of the releases: openssl dgst -sha256 -sign signing-key.pem
    SIGNATURE = (b"133a4ff2223168b584707c528793016894e9777a738810c3959fba05f353ae4731c22c94469aaa0e24273c464e1a5ed6d63bce5180d6fc0ecbb0e7ee924c74b9"
                 b"2587149bef93dba8d120561f2e27e82d8507fb6ab493dbc8382a71ede50c38fd66a4e993853d39d0dd8035a393538b59bf3c1409850ff6237a79f13eb547ed75"
                 b"44f34fd42ca0f208e2d6dae0985f531fcf4fb637944b0b56a1ef1d7c5a6e707e3cfd82925612a0f39d9c549b50b8896ec44a2ae6527883e87a313cde78ed3737"
                 b"73aef91e5a4c2e351ffee66c97ac993cdebf997f15e39a95431fb0e27ebebe9ca5b99de3e5c71ee28ba42165e2df0373fc37f6ef76f09f1ab5bf5ca60bed72fe"
                 b"68ca4ca8995c3c5e070eea4314550078eb23c04315f68d6ca58dc477b4f37f42210fdc2709410702e9e883e4e64f563a80aff569b5a2503e856a2e613ab56ed3"
                 b"6adc584a3dd51305076f640b690f64f9c9d0dd4b6125ff239bfdcb8632d5faf2fb2d8cb6ee75450cc461440d6e62259236b162f49d9ede16f84cc5f07cc97b9b")

    def test_the_key_of_the_releases(self):
        other = signing.sign(self.TEXT)
        for module in (releases, installer):
            with self.subTest(module.__name__):
                for signatures in (self.SIGNATURE, self.SIGNATURE + b"\n", other + self.SIGNATURE + b"\n"):
                    self.assertTrue(module.signed(self.TEXT, signatures))
                changed = b"0" + self.SIGNATURE[1:]
                for data, signatures in ((self.TEXT + b" ", self.SIGNATURE), (self.TEXT, changed), (self.TEXT, other), (self.TEXT, b""), (self.TEXT, b"0"),
                                         (self.TEXT, b"1"), (self.TEXT, b"-" + self.SIGNATURE), (self.TEXT, b"<html>"), (self.TEXT, b"\xff\n"),
                                         (self.TEXT, self.SIGNATURE[:-2]), (self.TEXT, b"1\n" * 8 + self.SIGNATURE)):
                    self.assertFalse(module.signed(data, signatures), signatures[:20])
                with mock.patch.object(module, "KEYS", (signing.MODULUS,) + module.KEYS):  # while one key replaces another
                    self.assertTrue(module.signed(self.TEXT, other) and module.signed(self.TEXT, self.SIGNATURE))

    def test_a_block_with_anything_else_in_it_is_no_signature(self):
        digest = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(self.TEXT).digest()
        for block in (b"\0\1" + b"\xff" * 8 + b"\0" + digest + b"\0" * 66, b"\0\1" + b"\xff" * 73 + b"\0" + digest + b"x",
                      b"\0\2" + b"\xff" * 74 + b"\0" + digest, b"\0\1" + b"\xff" * 74 + b"\0" + digest[:19] + b"\0" * 32, b"\0" * 96 + digest[19:]):
            made = b"%x" % pow(int.from_bytes(block, "big"), signing.PRIVATE, signing.MODULUS)
            for module in (releases, installer):
                with self.subTest(block=block[:12]), mock.patch.object(module, "KEYS", (signing.MODULUS,)):
                    self.assertTrue(module.signed(self.TEXT, signing.sign(self.TEXT)))
                    self.assertFalse(module.signed(self.TEXT, made))

    def test_the_updater_and_the_installer_check_the_same_way(self):
        for name in ("signed", "manifest"):
            self.assertEqual(inspect.getsource(getattr(releases, name)), inspect.getsource(getattr(installer, name)))
        for name in ("KEYS", "REPO", "API", "DOWNLOADS"):
            self.assertEqual(getattr(releases, name), getattr(installer, name))

    def test_a_network_error_is_not_taken_for_a_missing_signature(self):
        for module in (releases, installer):
            for error in (OSError("no network"), urllib.error.HTTPError("u", 503, "busy", {}, None)):
                with self.subTest(error=error), mock.patch.object(module, "fetch", side_effect=error), self.assertRaises(OSError):
                    module.manifest("v1.0.0", 1)

    def test_an_unattended_update_without_an_answer_about_the_signature_is_tried_again(self):
        packed = io.BytesIO()
        with tarfile.open(fileobj=packed, mode="w:gz") as archive:
            archive.add(str(ROOT / "agent_session_sync"), "repo/agent_session_sync")

        def fetch(url, timeout=60):
            if url.startswith(installer.TARBALL):
                return packed.getvalue()
            raise OSError("no network")
        for extra, status in (([], 1), (["--unattended", "2.4.0"], installer.TRY_LATER)):
            with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()) as output, mock.patch.object(installer, "fetch", fetch):
                self.assertEqual(installer.main(["--ref", "0" * 40, "--prefix", directory] + extra), status)
                self.assertIn("cannot download", output.getvalue())


@unittest.skipUnless(shutil.which("openssl") and shutil.which("git"), "signs with openssl what git has under a tag")
class SignReleaseTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        spec = importlib.util.spec_from_file_location("sign_release", str(ROOT / "tools/sign_release.py"))
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        installer.stage_from(ROOT, self.repo)
        (self.repo / "tests").mkdir()
        (self.repo / "tests/test_x.py").write_text("")
        self.tag = "v" + installer.vet(ROOT)
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "x")
        self.git("tag", self.tag)
        self.git("tag", "v0.0.1")
        self.keys = []
        for name in ("old.pem", "new.pem"):
            subprocess.run(["openssl", "genrsa", "-out", str(self.base / name), "1024"], check=True, stderr=subprocess.DEVNULL)
            modulus = subprocess.run(["openssl", "rsa", "-in", str(self.base / name), "-noout", "-modulus"], check=True, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL).stdout
            self.keys.append(int(modulus.split(b"=")[1], 16))

    def git(self, *words):
        subprocess.run(["git", "-C", str(self.repo)] + list(words), check=True, stdout=subprocess.DEVNULL)

    def run_tool(self, *words):
        with mock.patch.object(self.tool, "ROOT", self.repo), contextlib.redirect_stdout(io.StringIO()):
            return self.tool.main(list(words))

    def test_a_release_is_signed_and_checked(self):
        output = self.base / "out"
        make = [self.tag, "--key", str(self.base / "old.pem"), "--output", str(output)]
        with self.assertRaisesRegex(SystemExit, "a key that install.py knows"):
            self.run_tool(*make)
        self.assertFalse(output.exists())
        with mock.patch.object(self.tool.installer, "KEYS", (self.keys[0],)):
            (self.repo / "install.py").write_text("not committed")  # only what is tagged counts
            self.assertEqual(self.run_tool(*make), 0)
            self.assertEqual(self.run_tool(self.tag, "--check", str(output)), 0)
            with self.assertRaisesRegex(SystemExit, "v0.0.1 contains version"):
                self.run_tool("v0.0.1", "--check", str(output))
            release = json.loads((output / "release.json").read_text())
            self.assertEqual(release["files"]["install.py"], hashlib.sha256((ROOT / "install.py").read_bytes().replace(b"\r\n", b"\n")).hexdigest())
            self.assertFalse([name for name in release["files"] if name.startswith("tests")])
            # Two keys, for copies that know only one of them.
            self.assertEqual(self.run_tool(*(make + ["--key", str(self.base / "new.pem")])), 0)
        for key in self.keys:
            with mock.patch.object(self.tool.installer, "KEYS", (key,)):
                self.assertEqual(self.run_tool(self.tag, "--check", str(output)), 0)
                (output / "release.json").write_bytes((output / "release.json").read_bytes() + b" ")
                with self.assertRaisesRegex(SystemExit, "is not what"):
                    self.run_tool(self.tag, "--check", str(output))
                (output / "release.json").write_bytes((output / "release.json").read_bytes()[:-1])


if __name__ == "__main__":
    unittest.main()
