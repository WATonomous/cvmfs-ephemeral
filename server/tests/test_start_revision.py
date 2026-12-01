"""Every publish, the start's included, is above every revision an earlier lifetime published and is never signed
with a time older than one the nodes have seen, as long as the revision records or the clock are right; the start
never refuses, and while the clock is behind the last publish the server refuses changes with the reason.

Runs inside the server's image (it imports main.py and its dependencies, and writes under /cvmfs):
    docker run --rm --platform linux/amd64 -v "$PWD/server:/w:ro" --entrypoint sh <image> -c \
        'cd /w/src && python3 -m unittest discover -s /w/tests -p "test_start_revision.py" -v'

cvmfs_server is replaced by a model of one pod's manifest: mkfs starts a repository at revision 1, `publish -n N`
needs N above the current revision and signs with the wall clock. The nodes see every manifest of the pod they reach;
a revision at or below the highest they saw is a lockout, a timestamp older than the newest is a refusal."""
import asyncio
import ast
import errno
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException, UploadFile

import main

REAL_RUN = subprocess.run      # StartRevision replaces subprocess.run; the fresh-interpreter tests need the real one
HARNESS = Path(__file__).resolve().parent / "start_process_harness.py"
PRODUCTION_DIR, PRODUCTION_PREFIX = main.REVISION_DIR, main.REVISION_PREFIX
NOW = 2_000_000_000.0
DAY = 86_400


class FakeTime:
    def __init__(self, wall: float):
        self.wall, self.counter = wall, 1_000.0

    def time(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.counter

    def perf_counter(self) -> float:
        return self.counter

    def sleep(self, seconds: float):
        self.advance(seconds)

    def advance(self, seconds: float):
        """Real time passes (positive) or the wall clock is stepped (negative); the counter never goes back."""
        self.wall += seconds
        self.counter += max(0.0, seconds)


class Nodes:
    """What the nodes have seen, and what they refused."""

    def __init__(self):
        self.revision, self.timestamp = 0, 0
        self.lockouts, self.refused_timestamps, self.uncovered = [], [], []


class Pod:
    """One pod's repository (its own /srv) and the module state of the server process running in it."""

    def __init__(self, test, visible: bool = True):
        self.test, self.visible = test, visible
        self.manifest = test.storage / os.urandom(4).hex() / test.repo / ".cvmfspublished"
        self.manifest.parent.mkdir(parents=True)
        self.crash_before, self.crash_after = False, False
        self.publish_s = 0.0           # how long a publish takes before it signs
        self.state = None

    def revision(self) -> int:
        text = self.manifest.read_bytes().split(b"\n")
        return int(next(line for line in text if line.startswith(b"S"))[1:])

    def write(self, revision: int, timestamp: int):
        self.manifest.parent.mkdir(parents=True, exist_ok=True)     # the patch's start removes it before mkfs
        self.manifest.write_bytes(b"Cabc\nS%d\nT%d\n--\n\x00sig\n" % (revision, timestamp))

    def __call__(self, args, check=False, **kwargs):
        self.test.calls.append(args[1] if args[0] == "cvmfs_server" else args[0])
        if args[:2] == ["cvmfs_server", "mkfs"]:
            config = Path(f"/etc/cvmfs/repositories.d/{self.test.repo}/server.conf")
            config.parent.mkdir(parents=True)
            config.write_text("")
            self.write(1, 0)
        if args[:2] == ["cvmfs_server", "publish"]:
            if self.crash_before:
                self.crash_before = False
                raise subprocess.CalledProcessError(-9, args)
            self.test.clock.advance(self.publish_s)
            revision, signed = int(args[args.index("-n") + 1]), int(self.test.clock.time())
            assert revision > self.revision(), "cvmfs_server publishes forward only"
            if max([r for r, _ in self.test.records()], default=0) < revision:
                self.test.nodes.uncovered.append(revision)
            self.write(revision, signed)
            nodes = self.test.nodes
            if self.visible:
                if revision <= nodes.revision:
                    nodes.lockouts.append((revision, nodes.revision))
                elif signed < nodes.timestamp:
                    nodes.refused_timestamps.append((signed, nodes.timestamp))
                else:
                    nodes.revision, nodes.timestamp = revision, signed
            if self.crash_after:
                self.crash_after = False
                raise subprocess.CalledProcessError(-9, args)
        return subprocess.CompletedProcess(args, 0, "", "")

    def save(self):
        self.state = (main.LIFETIME, main.last_revision, main.last_timestamp, main.PROCESS_START, main.records_loaded)

    def activate(self):
        main.LIFETIME, main.last_revision, main.last_timestamp, main.PROCESS_START, main.records_loaded = self.state
        main.STORAGE_ROOT = self.manifest.parent.parent
        self.test.run.side_effect = self


class StartRevision(unittest.TestCase):
    def setUp(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        self.keys, self.storage = directory / "keys", directory / "srv"
        self.keys.mkdir()
        self.repo = "test-" + os.urandom(4).hex()
        self.tree = Path("/cvmfs") / self.repo
        self.tree.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tree)
        self.clock, self.nodes, self.calls = FakeTime(NOW), Nodes(), []
        self.run = mock.Mock()
        for patch in (mock.patch.object(main, "REVISION_DIR", self.keys), mock.patch.object(main, "time", self.clock),
                      mock.patch.object(main.subprocess, "run", self.run),
                      mock.patch.object(main, "notify", lambda repo_name: None),
                      mock.patch.object(main, "STORAGE_ROOT", self.storage),
                      mock.patch.object(main, "LIFETIME", "none"), mock.patch.object(main, "last_revision", 0),
                      mock.patch.object(main, "last_timestamp", 0), mock.patch.object(main, "PROCESS_START", 0.0),
                      mock.patch.object(main, "records_loaded", False)):
            patch.start()
            self.addCleanup(patch.stop)
        self.pod = None

    def records(self):
        return [record for record in map(main.read_record_file, main.record_files()) if record is not None]

    def start(self, visible: bool = True) -> Pod:
        """A new server process in a new pod (a container restart also starts from mkfs): mkfs, then the start's
        publish."""
        if self.pod is not None:
            self.pod.save()
        pod = Pod(self, visible)
        pod.write(1, 0)
        pod.state = (os.urandom(8).hex(), 0, 0, self.clock.monotonic(), False)
        pod.activate()
        self.pod = pod
        main.publish_first_revision(self.repo)
        return pod

    def publish(self, count: int = 1, every_s: float = 60):
        """Changes through the server's own route for them, the clean-up (housekeeping's publish, once a minute)."""
        for _ in range(count):
            self.clock.advance(every_s)
            (self.tree / main.TTL_FILENAME).write_text(json.dumps({}))
            main.clean(self.repo)

    def assert_nodes_never_locked_out(self):
        self.assertEqual(self.nodes.lockouts, [], "a revision at or below one the nodes saw was published")
        self.assertEqual(self.nodes.refused_timestamps, [], "a manifest older than one the nodes saw was published")


class TheStartPublishesAboveTheClockAndEveryRecord(StartRevision):
    def test_a_clock_ahead_of_the_record_wins(self):
        self.start()
        self.clock.advance(DAY)
        pod = self.start()
        self.assertEqual(pod.revision(), int(self.clock.time()))
        self.assert_nodes_never_locked_out()

    def test_a_record_ahead_of_a_clock_set_back_by_a_power_loss_wins_once_the_clock_passes_its_time(self):
        self.start()
        self.publish(10)
        seen = self.nodes.revision
        self.clock.advance(-DAY)
        pod = self.start()
        self.assertEqual(pod.revision(), 1, "nothing is published while the clock is behind the last publish")
        self.clock.advance(DAY)
        self.publish()
        self.assertGreater(pod.revision(), seen)
        self.assert_nodes_never_locked_out()

    def test_many_publishes_then_a_restart_with_the_clock_behind_stay_above_all_of_them(self):
        self.start()
        self.publish(500, every_s=1.5)
        seen = self.nodes.revision
        self.clock.advance(-3600)
        pod = self.start()
        self.clock.advance(3600 + 10)
        self.publish()
        self.assertGreater(pod.revision(), seen)
        self.assertEqual(self.nodes.uncovered, [], "the record covered every revision before it was published")
        self.assert_nodes_never_locked_out()

    def test_a_restart_within_the_second_of_the_last_publish_still_goes_above_it(self):
        self.start()
        for path in main.record_files():
            path.unlink()      # and with no record at all
        self.clock.advance(0.1)
        self.start()
        self.assert_nodes_never_locked_out()

    def test_an_absurdly_high_record_is_simply_continued_and_logged(self):
        (self.keys / (main.REVISION_PREFIX + "old")).write_text(f"revision {10 ** 15}\ntimestamp {int(NOW) - 10}\n")
        with self.assertLogs(main.logger, "WARNING") as logs:
            pod = self.start()
        self.assertEqual(pod.revision(), 10 ** 15 + 1)
        self.assertIn("ahead of the clock", "\n".join(logs.output))


class TheModelsViolationsCannotHappen(StartRevision):
    def test_a_crash_after_a_publish_then_a_clock_behind_does_not_reuse_its_revision(self):
        """The record is written ahead of each publish: updating it after the publish loses the last revision when
        the process dies in between, and a start with the clock behind then publishes it again."""
        self.start()
        self.publish(2)
        self.pod.crash_after = True
        with self.assertRaises(subprocess.CalledProcessError):
            self.publish()
        self.clock.advance(2 - 5000)
        pod = self.start()
        self.publish(90)
        self.assertGreater(pod.revision(), 1)
        self.assert_nodes_never_locked_out()

    def test_a_lost_record_on_a_right_clock_is_harmless_because_revisions_follow_the_clock(self):
        """No reservation: a start that used a reserved ceiling + 1 would drift ahead of a right clock, and losing the
        record alone would then put the next start below what the nodes saw."""
        for _ in range(3):
            self.start()
            self.clock.advance(5)
        for path in main.record_files():
            path.unlink()
        self.start()
        self.publish()
        self.assert_nodes_never_locked_out()

    def test_a_crash_between_the_record_and_the_publish_leaves_the_next_start_above_it(self):
        self.start()
        self.pod.crash_before = True
        with self.assertRaises(subprocess.CalledProcessError):
            self.publish()
        about_to_publish = int(self.clock.time())
        self.clock.advance(-DAY)
        pod = self.start()
        self.clock.advance(DAY)
        self.publish()
        self.assertGreater(pod.revision(), about_to_publish)
        self.assert_nodes_never_locked_out()

    def test_a_restart_inside_a_slow_publishs_duration_is_held_by_the_guard(self):
        """The nodes hold the manifest's timestamp, signed when a publish ends; the time taken before it is earlier
        by the publish's duration. A restart with the clock behind by less than that must still wait."""
        self.start()
        self.pod.publish_s = 120
        self.publish()
        self.assertEqual(max(t for _, t in self.records()), self.nodes.timestamp, "the signed time is recorded")
        self.clock.advance(2 - 60)     # restarted with the clock 58 s behind, inside the 120 s publish
        pod = self.start()
        self.assertEqual(pod.revision(), 1, "held by the guard")
        self.publish(3)
        self.assertGreater(pod.revision(), 1)
        self.assert_nodes_never_locked_out()

    def test_a_signed_time_out_of_range_is_ignored_and_cannot_wedge_the_guard(self):
        self.start()
        real_write = Pod.write
        with mock.patch.object(Pod, "write", lambda pod, revision, timestamp: real_write(pod, revision, 2 ** 60)), \
                self.assertLogs(main.logger, "ERROR") as logs:
            self.clock.advance(60)
            (self.tree / main.TTL_FILENAME).write_text(json.dumps({}))
            main.clean(self.repo)
        self.assertIn("out of range", "\n".join(logs.output))
        self.assertEqual(main.clock_behind_last_publish(), 0, "the guard is not held by the damaged time")
        self.assertLess(max(t for _, t in self.records()), 2 ** 53)

    def test_two_pods_at_once_cannot_lower_what_the_other_recorded(self):
        """A forced deletion can leave the old pod running while the new one starts; the nodes reach only the new
        one. Each lifetime writes its own file and a start takes the maximum over all of them."""
        old = self.start(visible=False)
        self.clock.advance(5000)       # the new pod's clock is far ahead
        self.start()
        seen = self.nodes.revision
        self.clock.advance(-5000 + 10)
        self.pod.save()
        old.activate()                 # the old pod, its clock right, publishes again into its own repository
        self.pod = old
        self.publish()
        self.assertGreaterEqual(max(r for r, _ in self.records()), seen, "the new pod's record is still there")
        third = self.start()           # a later start, the clock right again
        self.publish(90)
        self.assertGreater(third.revision(), seen)
        self.assert_nodes_never_locked_out()


class TheServingProcessLoadsTheRecordsItself(StartRevision):
    """The pod runs `init-cvmfs-repo … && start-server`: two processes, one after the other. The server's state must
    come from disk only."""

    def serve(self):
        """The start-server process: nothing in memory from the init but what is on disk; its lifespan runs."""
        main.LIFETIME, main.last_revision, main.last_timestamp, main.records_loaded = os.urandom(8).hex(), 0, 0, False
        scheduler = mock.patch.object(main, "scheduler", mock.Mock())
        scheduler.start()
        self.addCleanup(scheduler.stop)
        lifespan = main.fastapi_lifespan(main.fastapi_app)
        loop = asyncio.new_event_loop()
        loop.run_until_complete(lifespan.__aenter__())
        self.addCleanup(loop.close)
        self.addCleanup(lambda: loop.run_until_complete(lifespan.__aexit__(None, None, None)))
        return None

    def upload(self, client, name: str) -> int:
        """The upload route as the server runs it; its status code."""
        try:
            main.upload(self.repo, UploadFile(file=io.BytesIO(b"image"), filename=name), ttl_s=3600)
        except HTTPException as error:
            self.answer = error.detail
            return error.status_code
        return 200

    def test_with_the_clock_behind_and_the_record_ahead_the_server_refuses_skips_and_resumes(self):
        self.start()
        self.publish(3)
        seen = self.nodes.revision
        self.clock.advance(-600)
        init = self.start()            # the init process holds its publish
        self.assertEqual(init.revision(), 1)
        client = self.serve()
        self.assertEqual(self.upload(client, "image-1"), 503)
        self.assertIn("clock_behind_last_publish", self.answer)
        self.calls.clear()
        self.publish(1, every_s=1)
        self.assertNotIn("publish", self.calls, "housekeeping skipped in the server too")
        self.clock.advance(700)
        self.assertEqual(self.upload(client, "image-2"), 200)
        self.assertGreater(init.revision(), seen)
        self.assert_nodes_never_locked_out()

    def test_with_the_clock_right_the_server_continues_above_the_inits_revision_in_its_own_file(self):
        init = self.start()
        first = init.revision()
        client = self.serve()
        self.clock.advance(0.5)        # within the same second as the init's publish
        self.assertEqual(self.upload(client, "image-1"), 200)
        self.assertGreater(init.revision(), first)
        self.assertEqual(len(main.record_files()), 2, "one file per process, each only ever raised")
        self.assert_nodes_never_locked_out()

    def test_with_no_record_the_server_still_goes_above_the_inits_publish(self):
        init = self.start()
        for path in main.record_files():
            path.unlink()
        client = self.serve()
        self.clock.advance(0.5)
        self.assertEqual(self.upload(client, "image-1"), 200)
        self.assertGreater(init.revision(), int(NOW))
        self.assert_nodes_never_locked_out()

    def test_a_cli_command_in_a_third_process_loads_the_records_before_its_publish(self):
        self.start()
        self.publish(3)
        self.clock.advance(-600)
        main.LIFETIME, main.last_revision, main.last_timestamp, main.records_loaded = os.urandom(8).hex(), 0, 0, False
        self.calls.clear()
        self.publish(1, every_s=1)      # `python3 main.py clean <repo>`: no lifespan
        self.assertNotIn("publish", self.calls)
        self.assert_nodes_never_locked_out()


class EveryPublishingProcessLoadsTheRecords(StartRevision):
    """The container's command line, `init-cvmfs-repo <repo> && start-server`, as two processes: each is a fresh
    import of main.py, so nothing passes between them but the files."""

    def setUp(self):
        super().setUp()
        etc = Path(f"/etc/cvmfs/repositories.d/{self.repo}")
        self.addCleanup(shutil.rmtree, etc, True)
        gateway = Path("/etc/cvmfs/gateway/repo.json")
        saved = gateway.read_text()
        self.addCleanup(gateway.write_text, saved)
        for name in (f"{self.repo}.pub", f"{self.repo}.crt"):
            self.addCleanup(lambda name=name: Path(f"/var/www/html/cvmfs-meta/{name}").unlink(missing_ok=True))
        self.addCleanup(lambda: Path(f"/etc/cvmfs/keys/{self.repo}.gw").unlink(missing_ok=True))

    def process(self, pod: Pod):
        """A new python3 main.py process in this container: a fresh module, its clock and paths faked."""
        spec = importlib.util.spec_from_file_location(f"main_{os.urandom(4).hex()}", main.__file__)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.time, module.REVISION_DIR = self.clock, self.keys
        module.STORAGE_ROOT = pod.manifest.parent.parent
        module.PROCESS_START = self.clock.monotonic()
        module.notify = lambda repo_name: None
        module.scheduler = mock.Mock()
        self.run.side_effect = pod
        return module

    def container(self) -> tuple:
        """`init-cvmfs-repo <repo> && start-server` in a new pod: returns the pod and the serving module."""
        if self.pod is not None:
            self.pod.save()
        pod = Pod(self)
        self.pod = pod
        self.process(pod).init_cvmfs_repo(self.repo)
        server = self.process(pod)
        loop = asyncio.new_event_loop()
        served = []
        server.uvicorn.run = lambda app, **kwargs: served.append(loop.run_until_complete(
            app.router.lifespan_context(app).__aenter__()))
        server.start_server()
        self.assertEqual(len(served), 1, "start-server ran the app's lifespan")
        self.addCleanup(loop.close)
        return pod, server

    def upload(self, module, name: str) -> int:
        try:
            module.upload(self.repo, UploadFile(file=io.BytesIO(b"image"), filename=name), ttl_s=3600)
        except HTTPException as error:
            return error.status_code
        return 200

    def test_every_publishing_process_loads_the_records(self):
        self.start()
        self.publish(3)
        seen, recorded = self.nodes.revision, max(r for r, _ in self.records())
        self.clock.advance(-600)
        pod, server = self.container()
        self.assertEqual(pod.revision(), 1, "the init publishes nothing while the clock is behind")
        self.assertTrue(server.records_loaded)
        self.assertEqual(self.upload(server, "image-1"), 503)
        self.clock.advance(700)
        self.assertEqual(self.upload(server, "image-2"), 200)
        self.assertGreater(pod.revision(), recorded)
        self.assertGreater(pod.revision(), seen)
        own = self.keys / (main.REVISION_PREFIX + server.LIFETIME)
        self.assertTrue(own.exists(), "the server writes its own lifetime's file")
        self.assertEqual(len(main.record_files()), 2, "the earlier lifetime's, the server's; the held init wrote none")
        self.assert_nodes_never_locked_out()

    def test_every_entry_point_that_can_publish_goes_through_the_load_the_guard_and_the_write_ahead(self):
        source = Path(main.__file__).read_text()
        tree = __import__("ast").parse(source)
        callers = sorted(node.name for node in tree.body if isinstance(node, __import__("ast").FunctionDef)
                         and "publish(repo_name)" in __import__("ast").get_source_segment(source, node)
                         and node.name != "publish")
        entry_points = {"upload": lambda m: self.upload(m, f"new-{os.urandom(2).hex()}"),
                        "update_ttl": lambda m: m.update_ttl(self.repo, "image", 60),
                        "delete": lambda m: m.delete(self.repo, "image"),
                        "clean": lambda m: m.clean(self.repo),
                        "housekeeping": lambda m: m.housekeeping(),
                        "publish_first_revision": lambda m: m.publish_first_revision(self.repo),
                        "collect_garbage": lambda m: m.collect_garbage(self.repo),
                        "evict_until_within_limits": lambda m: m.evict_until_within_limits(self.repo, 1, 0, "x")}
        self.assertLessEqual(set(callers), set(entry_points), "a new path to publish() needs a line here")
        self.start()
        self.publish(3)
        self.clock.advance(-600)
        for name in callers + ["housekeeping"]:
            with self.subTest(entry_point=name):
                (self.tree / "image").mkdir(exist_ok=True)
                (self.tree / main.TTL_FILENAME).write_text(json.dumps({"image": {"expires_at": 0}}))
                module = self.process(self.pod)
                self.calls.clear()
                try:
                    entry_points[name](module)
                except HTTPException as error:
                    self.assertEqual(error.status_code, 503)
                self.assertTrue(module.records_loaded, "loaded before anything else")
                self.assertNotIn("publish", self.calls, "held by the guard")
        self.clock.advance(700)
        before = self.nodes.revision
        for name in callers + ["housekeeping"]:
            with self.subTest(entry_point=name, clock="right"):
                (self.tree / "image").mkdir(exist_ok=True)
                (self.tree / main.TTL_FILENAME).write_text(json.dumps({"image": {"expires_at": 0}}))
                module = self.process(self.pod)
                self.clock.advance(2)
                try:
                    entry_points[name](module)
                except Exception:
                    pass   # some need state another test sets up; what matters is every publish below
        self.assertGreater(self.nodes.revision, before, "the entry points published once the clock had passed")
        self.assertEqual(self.nodes.uncovered, [], "every revision was recorded before it was published")
        self.assert_nodes_never_locked_out()


class InFreshInterpreters(unittest.TestCase):
    """Each `python3 main.py …` process as a real new interpreter (start_process_harness.py): nothing is shared but
    the files under a temporary directory: the records, the manifest and what the nodes have seen."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        (self.directory / "keys").mkdir()
        self.repo = "test-" + os.urandom(4).hex()
        Path("/cvmfs", self.repo).mkdir(parents=True)
        self.addCleanup(shutil.rmtree, Path("/cvmfs", self.repo))

    def process(self, wall: float, action: str) -> dict:
        result = REAL_RUN([sys.executable, str(HARNESS), str(self.directory), self.repo, str(wall), action],
                          capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        return json.loads(result.stdout.strip().splitlines()[-1])

    def recorded(self) -> int:
        files = (self.directory / "keys").glob(main.REVISION_PREFIX + "*")
        return max(main.read_record_file(path)[0] for path in files if not path.name.endswith(".tmp"))

    def test_every_publishing_process_loads_the_records(self):
        self.process(NOW, "init")
        self.process(NOW + 60, "serve-upload")
        recorded = self.recorded()
        self.assertEqual(self.process(NOW - 600, "init")["revision"], 1, "the init holds its publish")
        held = self.process(NOW - 590, "serve-upload")
        self.assertEqual((held["status"], held["revision"]), (503, 1), "the server's own process is held too")
        resumed = self.process(NOW + 700, "serve-upload")
        self.assertEqual(resumed["status"], 200)
        self.assertGreater(resumed["revision"], recorded)
        self.assertEqual(resumed["lockouts"], [])

    def test_a_cli_command_that_publishes_loads_the_records_in_its_own_interpreter(self):
        self.process(NOW, "init")
        self.process(NOW + 60, "serve-upload")
        recorded = self.recorded()
        self.process(NOW - 600, "init")
        self.assertEqual(self.process(NOW - 590, "cli-clean")["revision"], 1, "held: the clean-up publishes nothing")
        published = self.process(NOW + 700, "cli-clean")
        self.assertGreater(published["revision"], recorded)
        self.assertEqual(published["lockouts"], [])

    def test_all_process_state_the_publish_path_rebinds_is_established_by_the_load(self):
        """Every module variable a function rebinds (`global`) is process state; the load must set each one, or a
        second process would start without it. Catches a new `global` the load does not set; does not catch state
        kept by mutating a module-level container, read from the environment at import, or held outside main.py."""
        tree = ast.parse(Path(main.__file__).read_text())
        functions = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
        rebound = {name for node in ast.walk(tree) if isinstance(node, ast.Global) for name in node.names}
        loaded = {name for node in ast.walk(functions["load_revision_records"]) if isinstance(node, ast.Global)
                  for name in node.names}
        self.assertEqual(rebound - loaded, set())


class WhileTheClockIsBehindTheLastPublishTheServerRefusesHonestly(StartRevision):
    def behind(self) -> Pod:
        self.start()
        self.publish(3)
        self.clock.advance(-600)
        return self.start()

    def test_changes_are_answered_503_with_the_reason_and_when_it_ends(self):
        self.behind()
        with self.assertRaises(HTTPException) as refused, self.assertLogs(main.logger, "WARNING") as logs:
            main.refuse_while_clock_behind()
        self.assertEqual(refused.exception.status_code, 503)
        self.assertIn("clock_behind_last_publish", refused.exception.detail)
        self.assertIn("resumes by itself in", refused.exception.detail)
        self.assertEqual(int(refused.exception.headers["Retry-After"]), main.clock_behind_last_publish() + 1)
        self.assertIn("GUARD ACTIVE", "\n".join(logs.output))
        (self.tree / "image").mkdir()
        (self.tree / main.TTL_FILENAME).write_text(json.dumps({"image": {"expires_at": NOW + DAY}}))
        self.calls.clear()
        for route, args in ((main.update_ttl, (self.repo, "image", 60)), (main.delete, (self.repo, "image"))):
            with self.subTest(route=route.__name__), self.assertRaises(HTTPException) as answered:
                route(*args)
            self.assertEqual(answered.exception.status_code, 503)
        self.assertEqual(self.calls, [], "refused before any transaction")

    def test_the_housekeeping_publish_is_skipped_and_nothing_is_opened(self):
        pod = self.behind()
        self.calls.clear()
        self.publish(1, every_s=1)
        self.assertNotIn("transaction", self.calls)
        self.assertNotIn("publish", self.calls)
        self.assertEqual(pod.revision(), 1)

    def test_publishing_resumes_by_itself_once_the_clock_passes(self):
        pod = self.behind()
        self.publish(12)           # 720 s: the clock passes the last publish after about 600 s
        self.assertGreater(pod.revision(), 1)
        self.assertEqual(main.clock_behind_last_publish(), 0)
        self.assert_nodes_never_locked_out()

    def test_a_publish_reached_while_behind_aborts_its_transaction_and_answers_503(self):
        self.start()
        main.last_timestamp = int(self.clock.time()) + 100
        with self.assertRaises(HTTPException) as refused:
            main.publish(self.repo)
        self.assertEqual(refused.exception.status_code, 503)
        self.assertIn("abort", self.calls)


class ARecordThatCannotBeUsedFallsBackToTheClock(StartRevision):
    def test_no_record_uses_the_clock_and_says_so(self):
        with self.assertLogs(main.logger, "WARNING") as logs:
            pod = self.start()
        self.assertEqual(pod.revision(), int(self.clock.time()))
        self.assertIn("No usable revision record", "\n".join(logs.output))

    def test_a_garbage_record_is_ignored_and_the_others_still_count(self):
        good = f"revision {int(NOW) + 50}\ntimestamp {int(NOW) - 100}\n"
        (self.keys / (main.REVISION_PREFIX + "good")).write_text(good)
        garbage = ("", "abc\n", "revision 1\n", "revision x\ntimestamp 1\n", "revision 1.5\ntimestamp 1\n")
        for n, text in enumerate(garbage):
            (self.keys / f"{main.REVISION_PREFIX}bad{n}").write_text(text)
        (self.keys / f"{main.REVISION_PREFIX}binary").write_bytes(b"\xff\xfe\x00")
        with self.assertLogs(main.logger, "ERROR") as logs:
            pod = self.start()
        self.assertEqual(pod.revision(), int(NOW) + 51)
        self.assertGreaterEqual(sum("Ignoring the revision record" in line for line in logs.output), 6)

    def test_values_out_of_range_are_damage_ignored_and_logged(self):
        for name, text in (("huge-revision", f"revision {2 ** 63}\ntimestamp {int(NOW)}\n"),
                           ("future-time", f"revision {int(NOW)}\ntimestamp {2 ** 60}\n"),
                           ("negative", f"revision -1\ntimestamp {int(NOW)}\n")):
            (self.keys / (main.REVISION_PREFIX + name)).write_text(text)
        with self.assertLogs(main.logger, "ERROR") as logs:
            pod = self.start()
        self.assertEqual(pod.revision(), int(self.clock.time()), "the clock, and no guard from the future time")
        for name in ("huge-revision", "future-time", "negative"):
            self.assertTrue(any(name in line and "out of range" in line for line in logs.output), name)

    def test_a_publish_failure_at_start_with_the_record_ahead_raises_and_never_publishes_at_the_clock(self):
        """As in today's server, a failed first publish ends the start (the container exits and is restarted);
        publishing at the clock instead would go below what the nodes saw."""
        ahead = f"revision {int(NOW) + 5000}\ntimestamp {int(NOW) - 10}\n"
        (self.keys / (main.REVISION_PREFIX + "old")).write_text(ahead)
        self.nodes.revision = int(NOW) + 5000
        real = Pod.__call__
        failures = []

        def first_publish_fails(pod, args, check=False, **kwargs):
            if args[:2] == ["cvmfs_server", "publish"] and not failures:
                failures.append(args)
                raise subprocess.CalledProcessError(1, args)
            return real(pod, args, check, **kwargs)
        with mock.patch.object(Pod, "__call__", first_publish_fails), \
                self.assertRaises(subprocess.CalledProcessError):
            self.start()
        self.assertEqual(len(failures), 1, "no second publish at the clock")
        self.assertEqual(self.pod.revision(), 1)
        self.assert_nodes_never_locked_out()

    def test_a_read_only_volume_still_starts_and_publishes_and_says_so(self):
        real_open = os.open

        def read_only(path, flags, *args):
            if flags & os.O_WRONLY:
                raise OSError(errno.EROFS, "Read-only file system", str(path))
            return real_open(path, flags, *args)
        with mock.patch.object(main.os, "open", read_only), self.assertLogs(main.logger, "ERROR") as logs:
            pod = self.start()
            self.publish(3)
        self.assertEqual(pod.revision(), int(self.clock.time()))
        self.assertIn("REVISION RECORD UNWRITABLE", "\n".join(logs.output))
        self.assert_nodes_never_locked_out()

    def test_an_absent_volume_still_starts_and_publishes(self):
        with mock.patch.object(main, "REVISION_DIR", self.keys / "absent"), self.assertLogs(main.logger, "ERROR"):
            pod = self.start()
            self.publish(2)
        self.assertEqual(pod.revision(), int(self.clock.time()))


class TheRecordFiles(StartRevision):
    def test_each_is_written_atomically_with_a_line_saying_what_it_is(self):
        self.assertTrue(main.write_revision_record(42, 7))
        files = [p.name for p in self.keys.iterdir()]
        self.assertEqual(files, [main.REVISION_PREFIX + main.LIFETIME], "one file per lifetime, no temporary left")
        text = (self.keys / files[0]).read_text()
        self.assertTrue(text.startswith("# cvmfs-ephemeral:"))
        self.assertEqual(main.read_record_file(self.keys / files[0]), (42, 7))

    def test_the_file_and_then_its_directory_are_synced(self):
        synced, real_fsync = [], os.fsync

        def recording_fsync(fd):
            synced.append("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
            real_fsync(fd)
        with mock.patch.object(main.os, "fsync", recording_fsync):
            main.write_revision_record(7, 7)
        self.assertEqual(synced, ["file", "directory"])

    def test_the_server_never_deletes_another_lifetimes_record_or_any_other_file(self):
        other = self.keys / (main.REVISION_PREFIX + "older")
        other.write_text(f"revision {int(NOW) - 100}\ntimestamp {int(NOW) - 100}\n")
        os.utime(other, (NOW - 30 * DAY, NOW - 30 * DAY))
        stale = self.keys / (main.REVISION_PREFIX + "crashed.tmp")
        stale.write_text("revision 1\n")
        key = self.keys / "repo.example.key"
        key.write_text("secret")
        self.start()
        self.publish(3)
        self.assertTrue(other.exists() and stale.exists() and key.exists())

    def test_they_sit_on_the_keys_volume_under_fixed_names_that_are_not_keys(self):
        self.assertEqual(PRODUCTION_DIR, Path("/etc/cvmfs/keys"))
        self.assertEqual(PRODUCTION_PREFIX, "cvmfs-ephemeral-revision-")

    def test_every_publish_in_the_server_goes_through_the_record(self):
        source = Path(main.__file__).read_text()
        self.assertEqual(source.count('"publish"'), 1, "only publish() calls cvmfs_server publish")
        self.assertEqual(source.count('["cvmfs_server", "publish", "-n", str(revision), repo_name]'), 1)


if __name__ == "__main__":
    unittest.main()
