"""Capacity is what the repository stores, and eviction runs after the upload is published.

Runs inside the server's image as root (it writes under /cvmfs, as upload() does):
    docker run --rm --platform linux/amd64 -v "$PWD/server:/w:ro" --entrypoint sh <image> -c \
        'cd /w/src && python3 -m unittest discover -s /w/tests -v'

cvmfs_server is replaced by a model of what matters here: publish stores each distinct file content once, and
garbage collection keeps the objects of the current and the previous revision."""
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import main

REAL_RUN = subprocess.run      # the tests replace subprocess.run with the model below


class FakeCvmfsServer:
    """publish snapshots the tree into the store: each distinct file content once, and one catalog object per catalog
    (the root, and one per directory holding a .cvmfscatalog marker), whose content lists that catalog's entries, so an
    unchanged nested catalog keeps its object; gc keeps the last two revisions' objects. fail = {command: exception}."""

    ENTRY_BYTES = 100      # about what a catalog row costs

    def __init__(self, tree: Path, store: Path):
        self.tree, self.store, self.calls, self.revisions, self.fail = tree, store, [], [], {}
        self.root_catalog_bytes = []
        self.publishes_before_failure = None

    def catalogs(self) -> dict:
        """{catalog root: its entries}: an entry belongs to the deepest catalog root above it."""
        roots = [self.tree] + sorted(path.parent for path in self.tree.rglob(".cvmfscatalog"))
        entries = {root: [] for root in roots}
        for path in sorted(self.tree.rglob("*")):
            owner = max((root for root in roots if root in path.parents), key=lambda root: len(root.parts))
            entries[owner].append(f"{path.relative_to(self.tree)} {path.stat().st_size if path.is_file() else 0}")
        return entries

    def __call__(self, args, check=False, **kwargs):
        command = args[1] if args[0] == "cvmfs_server" else args[0]
        self.calls.append(command)
        if command in self.fail:
            raise self.fail[command]
        if command == "publish" and self.publishes_before_failure is not None:
            if self.publishes_before_failure == 0:
                raise subprocess.CalledProcessError(1, args)
            self.publishes_before_failure -= 1
        if args[:2] == ["cvmfs_server", "publish"]:
            objects = {}
            for path in self.tree.rglob("*"):
                if path.is_file() and path.name != main.TTL_FILENAME:
                    data = path.read_bytes()
                    objects[hashlib.sha1(data).hexdigest()] = data
            for root, rows in self.catalogs().items():
                catalog = "\n".join(rows).encode().ljust(self.ENTRY_BYTES * len(rows), b" ")
                objects[hashlib.sha1(b"catalog" + catalog).hexdigest()] = catalog
                if root == self.tree:
                    self.root_catalog_bytes.append(len(catalog))
            self.revisions.append(set(objects))
            for digest, data in objects.items():
                (self.store / digest).write_bytes(data)
        elif args[:2] == ["cvmfs_server", "gc"]:
            keep = set().union(*self.revisions[-2:])
            for path in self.store.iterdir():
                if path.name not in keep:
                    path.unlink()
        return subprocess.CompletedProcess(args, 0, "", "")


class Repository(unittest.TestCase):
    def setUp(self):
        self.repo = "test-" + os.urandom(4).hex()
        self.tree = Path("/cvmfs") / self.repo
        self.tree.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tree)
        storage = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, storage)
        self.store = storage / self.repo
        self.store.mkdir()
        self.fake = FakeCvmfsServer(self.tree, self.store)
        (storage / "keys").mkdir()
        for patch in (mock.patch.object(main, "STORAGE_ROOT", storage), mock.patch.object(main.subprocess, "run", self.fake),
                      mock.patch.object(main, "notify", lambda repo_name: None),
                      mock.patch.object(main, "REVISION_DIR", storage / "keys")):
            patch.start()
            self.addCleanup(patch.stop)
        self.ttl = {}

    def add_image(self, name: str, files: dict, expires_at: float):
        """An image already in the repository: its tree, its ttl entry, and a publish."""
        for relative, data in files.items():
            path = self.tree / name / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.ttl[name] = {"expires_at": expires_at}
        (self.tree / main.TTL_FILENAME).write_text(json.dumps(self.ttl))
        self.fake(["cvmfs_server", "publish", self.repo])

    def names(self):
        return sorted(json.loads((self.tree / main.TTL_FILENAME).read_text()))


SHARED = {f"lib/{n}": bytes([n]) * 100_000 for n in range(10)}    # 1 MB that near-identical images share


def variant(n: int) -> dict:
    """A near-identical image as uploads now store it: the shared files, about 10 KB of its own, its catalog marker."""
    return {**SHARED, "etc/build-id": f"variant {n}".encode() * 1000, ".cvmfscatalog": b""}


class TheStoredSizeIsWhatTheStoreAllocates(Repository):
    def test_it_matches_du_and_counts_each_inode_once_without_following_links(self):
        (self.store / "a").write_bytes(b"x" * 10_000)
        os.link(self.store / "a", self.store / "hardlink-to-a")
        os.symlink("/usr/bin/python3", self.store / "link")
        du = int(REAL_RUN(["du", "-s", "--block-size=1", str(self.store)], capture_output=True, check=True).stdout.split()[0])
        self.assertEqual(main.get_stored_size(self.repo), du)

    def test_near_identical_images_cost_only_their_differences(self):
        self.add_image("image-1", variant(1), 100)
        main.collect_garbage(self.repo)                         # as housekeeping does every minute
        one = main.get_stored_size(self.repo)
        for n in range(2, 11):
            self.add_image(f"image-{n}", variant(n), 100 + n)
        main.collect_garbage(self.repo)
        ten = main.get_stored_size(self.repo)
        self.assertGreater(one, 1_000_000)
        self.assertLess(ten - one, 9 * 20_000, "nine more images add only their own 10 KB files and catalogs")


class EvictionRunsAfterThePublishOnWhatIsStored(Repository):
    def test_under_the_limit_nothing_is_evicted_and_nothing_is_published(self):
        self.add_image("image-1", variant(1), 100)
        self.fake.calls.clear()
        self.assertEqual(main.evict_until_within_limits(self.repo, 10_000_000, 0, keep="image-1"), 0)
        self.assertEqual(self.fake.calls, [])

    def test_the_soonest_to_expire_goes_first_and_eviction_stops_once_it_fits(self):
        for n, expires_at in ((1, 300), (2, 100), (3, 200)):
            self.add_image(f"image-{n}", {f"own-{n}": bytes([n]) * 400_000}, expires_at)
        limit = main.get_stored_size(self.repo) - 300_000
        evicted = main.evict_until_within_limits(self.repo, limit, 0, keep="image-1")
        self.assertEqual((evicted, self.names()), (1, ["image-1", "image-3"]), "image-2 expired soonest")
        self.assertLessEqual(main.get_stored_size(self.repo), limit)

    def test_an_eviction_frees_bytes_only_after_one_more_publish_and_a_garbage_collection(self):
        """Garbage collection keeps the previous revision; without the empty publish nothing would be freed and
        eviction would go on removing names."""
        for n in range(1, 4):
            self.add_image(f"image-{n}", {f"own-{n}": bytes([n]) * 400_000}, 100 * n)
        limit = main.get_stored_size(self.repo) - 300_000
        self.fake.calls.clear()
        self.assertEqual(main.evict_until_within_limits(self.repo, limit, 0, keep="image-3"), 1)
        self.assertEqual(self.fake.calls, ["transaction", "publish", "gc",                  # what earlier removals left
                                           "transaction", "publish", "transaction", "publish", "gc"])

    def test_evicting_near_identical_images_frees_little_so_it_goes_on_until_it_fits(self):
        self.add_image("image-1", variant(1), 100)
        for n in range(2, 6):
            self.add_image(f"image-{n}", variant(n), 100 + n)
        self.add_image("big", {"blob": b"b" * 2_000_000}, 1000)
        main.collect_garbage(self.repo)                         # so the limit below is reached only by evicting
        stored = main.get_stored_size(self.repo)
        evicted = main.evict_until_within_limits(self.repo, stored - 30_000, 0, keep="big")
        self.assertGreaterEqual(evicted, 2, "each near-identical image frees only its own files and catalog")
        self.assertLessEqual(main.get_stored_size(self.repo), stored - 30_000)

    def test_the_upload_just_published_is_never_evicted(self):
        self.add_image("old", {"own": b"o" * 100_000}, 100)
        self.add_image("huge", {"own": b"h" * 3_000_000}, 200)
        main.evict_until_within_limits(self.repo, 1_000_000, 0, keep="huge")
        self.assertEqual(self.names(), ["huge"], "it stays, though alone it is over the limit")

    def test_garbage_from_an_earlier_removal_is_freed_before_anything_is_evicted(self):
        self.add_image("expired", {"own": b"e" * 1_000_000}, 50)
        self.add_image("kept", {"own": b"k" * 100_000}, 100)
        shutil.rmtree(self.tree / "expired")                    # as housekeeping's clean does, before its next gc
        del self.ttl["expired"]
        (self.tree / main.TTL_FILENAME).write_text(json.dumps(self.ttl))
        self.fake(["cvmfs_server", "publish", self.repo])
        self.assertEqual(main.evict_until_within_limits(self.repo, 500_000, 0, keep="new"), 0)
        self.assertEqual(self.names(), ["kept"])


class TheUploadIsPublishedBeforeAnyEviction(Repository):
    def test_upload_publishes_then_evicts_and_answers_as_before(self):
        self.add_image("old", {"own": b"o" * 1_000_000}, 100)
        upload = mock.Mock(filename="new", content_type="application/octet-stream", file=io.BytesIO(b"n" * 1_000_000))
        with mock.patch.object(main, "MAX_REPO_SIZE_BYTES", 1_500_000):
            self.fake.calls.clear()
            answer = main.upload(self.repo, upload, unpack=False, overwrite=True, ttl_s=60)
        self.assertEqual(self.fake.calls[:2], ["transaction", "publish"], "the upload's own publish comes first")
        self.assertEqual(self.names(), ["new"])
        self.assertEqual(set(answer), {"filename", "content_type", "expires_at", "upload_time_s", "publish_time_s"})

    def test_a_failed_eviction_still_answers_the_published_upload(self):
        self.add_image("old", {"own": b"o" * 1_000_000}, 100)
        upload = mock.Mock(filename="new", content_type="application/octet-stream", file=io.BytesIO(b"n" * 1_000_000))
        with mock.patch.object(main, "MAX_REPO_SIZE_BYTES", 1_500_000), \
                mock.patch.object(main, "evict_until_within_limits", side_effect=RuntimeError("gc failed")):
            answer = main.upload(self.repo, upload, unpack=False, overwrite=True, ttl_s=60)
        self.assertEqual(answer["filename"], "new")
        self.assertEqual(self.fake.calls[-1], "abort", "a transaction the eviction left open is aborted")

    def test_a_publish_failing_inside_the_eviction_loop_is_aborted_and_the_upload_still_answers(self):
        self.add_image("old", {"own": b"o" * 100_000}, 100)
        upload = mock.Mock(filename="new", content_type="application/octet-stream", file=io.BytesIO(b"n" * 100_000))
        self.fake.publishes_before_failure = 1                  # the upload's own publish, then the eviction's fails
        with mock.patch.object(main, "MAX_REPO_SIZE_BYTES", 0), mock.patch.object(main, "MAX_NAMES", 1):
            self.fake.calls.clear()
            answer = main.upload(self.repo, upload, unpack=False, overwrite=True, ttl_s=60)
        self.assertEqual(answer["filename"], "new")
        self.assertEqual(self.fake.calls, ["transaction", "publish", "transaction", "publish", "abort"])


class TheNameLimitIsABackstop(Repository):
    def test_beyond_the_name_limit_the_soonest_to_expire_go_and_the_new_upload_stays(self):
        for n, expires_at in ((1, 300), (2, 100), (3, 200), (4, 50)):
            self.add_image(f"image-{n}", variant(n), expires_at)
        evicted = main.evict_until_within_limits(self.repo, 0, 2, keep="image-4")
        self.assertEqual((evicted, self.names()), (2, ["image-1", "image-4"]), "image-2 and image-3 expire soonest")

    def test_within_both_limits_nothing_happens(self):
        self.add_image("image-1", variant(1), 100)
        self.fake.calls.clear()
        self.assertEqual(main.evict_until_within_limits(self.repo, 10_000_000, 60, keep="image-1"), 0)
        self.assertEqual(self.fake.calls, [])


class EachImageHasItsOwnCatalog(Repository):
    def test_an_unpacked_upload_gets_a_nested_catalog_marker_at_its_top(self):
        def unpack(source, dest):
            (dest / "usr/bin").mkdir(parents=True)
            (dest / "usr/bin/tool").write_bytes(source.read())
        upload = mock.Mock(filename="image", content_type="application/octet-stream", file=io.BytesIO(b"tool"))
        with mock.patch.object(main, "docker_unpack", unpack):
            main.upload(self.repo, upload, unpack=True, overwrite=True, ttl_s=60)
        self.assertTrue((self.tree / "image" / ".cvmfscatalog").is_file())
        self.assertEqual((self.tree / "image" / "usr/bin/tool").read_bytes(), b"tool")

    def test_with_markers_the_root_catalog_does_not_grow_with_the_images(self):
        files = {f"lib/{n}": bytes([n]) * 10 for n in range(200)}
        for n in range(1, 11):
            self.add_image(f"image-{n}", {**files, ".cvmfscatalog": b""}, 100 + n)
        with_markers = self.fake.root_catalog_bytes[-1]
        for n in range(11, 21):
            self.add_image(f"flat-{n}", files, 100 + n)
        self.assertLess(with_markers, 3 * 100 * 10, "the root lists only the image directories and ttl.json")
        self.assertGreater(self.fake.root_catalog_bytes[-1], 10 * 200 * 100, "without markers every file is a root row")

    def test_removing_an_image_with_its_own_catalog_frees_its_catalog_and_files(self):
        for n in (1, 2):
            self.add_image(f"image-{n}", {"own": bytes([n]) * 200_000, ".cvmfscatalog": b""}, 100 * n)
        before = main.get_stored_size(self.repo)
        self.assertEqual(main.evict_until_within_limits(self.repo, before - 100_000, 0, keep="image-2"), 1)
        self.assertLessEqual(main.get_stored_size(self.repo), before - 200_000)


class TheStartRemovesWhatAnEarlierContainerLeft(Repository):
    def test_a_restarted_container_counts_none_of_the_objects_it_cannot_reach(self):
        (self.store / "leaked-object").write_bytes(b"l" * 5_000_000)
        etc = Path(f"/etc/cvmfs/repositories.d/{self.repo}")
        self.addCleanup(shutil.rmtree, etc, True)

        def mkfs(args, check=False, **kwargs):
            if args[:2] == ["cvmfs_server", "mkfs"]:
                etc.mkdir(parents=True)
                (etc / "server.conf").write_text("")
                (self.store / "data").mkdir(parents=True)
            return subprocess.CompletedProcess(args, 0, "", "")
        gateway = Path("/etc/cvmfs/gateway/repo.json")
        saved = gateway.read_text()
        self.addCleanup(gateway.write_text, saved)
        for name in (f"{self.repo}.pub", f"{self.repo}.crt"):
            self.addCleanup(lambda name=name: Path(f"/var/www/html/cvmfs-meta/{name}").unlink(missing_ok=True))
        self.addCleanup(lambda: Path(f"/etc/cvmfs/keys/{self.repo}.gw").unlink(missing_ok=True))
        with mock.patch.object(main.subprocess, "run", mkfs):
            main.init_cvmfs_repo(self.repo)
        self.assertFalse((self.store / "leaked-object").exists())
        self.assertLess(main.get_stored_size(self.repo), 100_000)



class TheStartRefusesARepositoryNameThatIsNotPlain(unittest.TestCase):
    def test_an_empty_name_an_absolute_path_and_dot_dot_stop_the_start_before_any_path_is_touched(self):
        calls = []
        with mock.patch.object(main.subprocess, "run", lambda *args, **kwargs: calls.append(args)), \
                mock.patch.object(main.shutil, "rmtree", lambda *args, **kwargs: calls.append(args)):
            for name in ("", "/srv/cvmfs", "..", ".", ".hidden", "a/../b"):
                with self.assertRaises(SystemExit, msg=repr(name)) as refused:
                    main.init_cvmfs_repo(name)
                self.assertIn("not a plain DNS-style name", str(refused.exception.code))
        self.assertEqual(calls, [], "nothing was run or removed")

    def test_the_production_name_is_plain(self):
        self.assertTrue(main.is_plain_repo_name("cvmfs-ephemeral.cluster.watonomous.ca"))


if __name__ == "__main__":
    unittest.main()
