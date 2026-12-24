"""An installed copy that updates itself from the releases on GitHub."""
import isolation  # noqa: F401  (first: keeps tests off the real state and config)
import contextlib
import io
import json
import os
import subprocess
import sys
import tarfile
import time
import unittest
from pathlib import Path
from unittest import mock

from test_installer import FAKE_CRONTAB, ROOT, InPlace, installer
from agent_session_sync import releases

# Stands in for GitHub in every process of a test: it serves the files in $FAKE_GITHUB and logs each request.
FAKE_GITHUB = """
import io, os, urllib.request
def urlopen(request, timeout=None):
    root, name = os.environ["FAKE_GITHUB"], request.full_url.split("://", 1)[1].replace("/", "_")
    with open(os.path.join(root, "requests"), "a") as log:
        log.write(name + chr(10))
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
        self.custom_install(self.state)
        self.install("--managed")
        self.copilot = self.home / ".copilot/hooks/agent-session-sync.json"
        self.prefix = self.home / ".local/share/agent-session-sync"
        self.version = installer.vet(ROOT)

    def publish(self, version, change=None, **release):
        """Make this checkout the release, with another version and change(its folder)."""
        sha = "{:040x}".format(abs(hash(version)))
        tree = self.base / "trees" / ("repo-" + sha)
        tree.mkdir(parents=True)
        installer.stage_from(ROOT, tree)
        init = tree / "agent_session_sync/__init__.py"
        init.write_text(init.read_text().replace(self.version, version))
        if change:
            change(tree)
        packed = io.BytesIO()
        with tarfile.open(fileobj=packed, mode="w:gz") as archive:
            archive.add(str(tree), tree.name)
        api = "api.github.com_repos_faratech_agent-session-sync_"
        for name, data in ((api + "releases_latest", json.dumps(dict({"tag_name": "v" + version}, **release)).encode()),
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
        self.assertEqual(len(self.requests()), 4)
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
        script = self.base / "install.py"
        script.write_bytes((ROOT / "install.py").read_bytes())  # as downloaded: no checkout around it
        commit = "{:040x}".format(abs(hash("99.1.0")))
        # `update` of 2.4.0 hands on a commit, whether or not its user typed a ref.
        for ref, stays in (("v99.1.0", True), (commit, False)):
            with self.subTest(ref=ref):
                result = subprocess.run([sys.executable, str(script), "--ref", ref, "--managed"], env=self.env, cwd=str(self.base),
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
        update = subprocess.Popen([sys.executable, str(ROOT / "install.py"), "--ref", "v99.1.0", "--unattended", self.version, "--prefix", str(self.prefix),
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


if __name__ == "__main__":
    unittest.main()
