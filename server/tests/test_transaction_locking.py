"""Existence checks in upload(), update_ttl(), and delete() run under transaction_lock so concurrent
requests observe committed state rather than an in-progress or aborted transaction."""
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import main


class TransactionalFakeCvmfs:
    """Models cvmfs_server transaction/publish/abort by snapshotting the repo directory on transaction
    start and restoring that snapshot on abort."""

    def __init__(self, tree: Path):
        self.tree = tree
        self.calls = []
        self._snapshot = None

    def _copy_tree(self, src: Path, dst: Path):
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst)

    def __call__(self, args, check=False, **kwargs):
        command = args[1] if args[0] == "cvmfs_server" else args[0]
        self.calls.append(command)
        if args[:2] == ["cvmfs_server", "transaction"]:
            self._snapshot = Path(tempfile.mkdtemp())
            self._copy_tree(self.tree, self._snapshot / "repo")
        elif args[:2] == ["cvmfs_server", "abort"]:
            if self._snapshot is not None:
                self._copy_tree(self._snapshot / "repo", self.tree)
                shutil.rmtree(self._snapshot)
                self._snapshot = None
        elif args[:2] == ["cvmfs_server", "publish"]:
            if self._snapshot is not None:
                shutil.rmtree(self._snapshot)
                self._snapshot = None
        return subprocess.CompletedProcess(args, 0, "", "")


class TransactionLocking(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.repo = "test-" + os.urandom(4).hex()
        self.tree = self.root / self.repo
        self.tree.mkdir(parents=True)
        self.keys = self.root / "keys"
        self.keys.mkdir()
        self.fake = TransactionalFakeCvmfs(self.tree)
        for patch in (
            mock.patch.object(main, "CVMFS_ROOT", self.root),
            mock.patch.object(main, "STORAGE_ROOT", self.root / "storage"),
            mock.patch.object(main, "REVISION_DIR", self.keys),
            mock.patch.object(main, "MAX_REPO_SIZE_BYTES", 0),
            mock.patch.object(main, "MAX_NAMES", 0),
            mock.patch.object(main.subprocess, "run", self.fake),
            mock.patch.object(main, "notify", lambda repo_name: None),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def _seed_file(self, name: str, content: bytes = b"initial", expires_at: float = 9999999999.0):
        (self.tree / name).write_bytes(content)
        ttl_path = self.tree / main.TTL_FILENAME
        ttl_obj = json.loads(ttl_path.read_text()) if ttl_path.exists() else {}
        ttl_obj[name] = {"expires_at": expires_at}
        ttl_path.write_text(json.dumps(ttl_obj))

    def test_concurrent_upload_without_overwrite_does_not_clobber_published_file(self):
        in_first_upload = threading.Event()
        release_first_upload = threading.Event()

        class BlockingFile:
            def read(self):
                in_first_upload.set()
                release_first_upload.wait(timeout=5)
                return b"first"

        first = mock.Mock(filename="img", content_type="application/octet-stream", file=BlockingFile())
        second = mock.Mock(filename="img", content_type="application/octet-stream", file=io.BytesIO(b"second"))
        results = {}

        def run_first():
            results["first"] = main.upload(self.repo, first, unpack=False, overwrite=False, ttl_s=60)

        def run_second():
            try:
                results["second"] = main.upload(self.repo, second, unpack=False, overwrite=False, ttl_s=60)
            except main.HTTPException as exc:
                results["second_exc"] = exc

        t1 = threading.Thread(target=run_first)
        t1.start()
        self.assertTrue(in_first_upload.wait(timeout=5))

        t2 = threading.Thread(target=run_second)
        t2.start()
        # Give t2 a moment to reach transaction_lock while dest does not yet exist on disk.
        t2.join(timeout=0.05)
        self.assertTrue(t2.is_alive(), "second upload should block on transaction_lock")

        release_first_upload.set()
        t1.join(timeout=5)
        t2.join(timeout=5)

        self.assertEqual(results["first"]["filename"], "img")
        self.assertIn("second_exc", results)
        self.assertEqual(results["second_exc"].status_code, 409)
        self.assertEqual((self.tree / "img").read_bytes(), b"first")
        self.assertEqual(self.fake.calls, ["transaction", "publish"])

    def test_concurrent_upload_without_overwrite_waits_for_aborted_upload_and_succeeds(self):
        dir_created = threading.Event()
        release_abort = threading.Event()

        def failing_unpack(source, dest):
            dest.mkdir(parents=True)
            (dest / "partial").write_bytes(b"incomplete")
            dir_created.set()
            release_abort.wait(timeout=5)
            raise RuntimeError("unpack failed")

        def succeeding_unpack(source, dest):
            dest.mkdir(parents=True)
            (dest / "good").write_bytes(source.read())

        call_count = 0

        def unpack_dispatch(source, dest):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                failing_unpack(source, dest)
            else:
                succeeding_unpack(source, dest)

        first = mock.Mock(filename="img", content_type="application/octet-stream", file=io.BytesIO(b"bad"))
        second = mock.Mock(filename="img", content_type="application/octet-stream", file=io.BytesIO(b"good"))
        results = {}

        with mock.patch.object(main, "docker_unpack", unpack_dispatch):
            def run_first():
                try:
                    main.upload(self.repo, first, unpack=True, overwrite=False, ttl_s=60)
                except main.HTTPException as exc:
                    results["first_exc"] = exc

            def run_second():
                results["second"] = main.upload(self.repo, second, unpack=True, overwrite=False, ttl_s=60)

            t1 = threading.Thread(target=run_first)
            t1.start()
            self.assertTrue(dir_created.wait(timeout=5))
            self.assertTrue((self.tree / "img").exists(), "uncommitted directory exists during unpack")

            t2 = threading.Thread(target=run_second)
            t2.start()
            t2.join(timeout=0.05)
            self.assertTrue(t2.is_alive(), "second upload must wait for transaction_lock instead of raising 409 early")

            release_abort.set()
            t1.join(timeout=5)
            t2.join(timeout=5)

        self.assertEqual(results["first_exc"].status_code, 500)
        self.assertEqual(results["second"]["filename"], "img")
        self.assertEqual((self.tree / "img" / "good").read_bytes(), b"good")
        self.assertFalse((self.tree / "img" / "partial").exists())

    def test_update_ttl_racing_with_aborted_upload_returns_404_with_no_ghost_ttl(self):
        dir_created = threading.Event()
        release_abort = threading.Event()

        def failing_unpack(source, dest):
            dest.mkdir(parents=True)
            dir_created.set()
            release_abort.wait(timeout=5)
            raise RuntimeError("unpack failed")

        first = mock.Mock(filename="img", content_type="application/octet-stream", file=io.BytesIO(b"bad"))
        results = {}

        with mock.patch.object(main, "docker_unpack", failing_unpack):
            def run_upload():
                try:
                    main.upload(self.repo, first, unpack=True, overwrite=False, ttl_s=60)
                except main.HTTPException as exc:
                    results["upload_exc"] = exc

            def run_ttl():
                try:
                    results["ttl"] = main.update_ttl(self.repo, "img", ttl_s=600)
                except main.HTTPException as exc:
                    results["ttl_exc"] = exc

            t1 = threading.Thread(target=run_upload)
            t1.start()
            self.assertTrue(dir_created.wait(timeout=5))

            t2 = threading.Thread(target=run_ttl)
            t2.start()
            t2.join(timeout=0.05)
            self.assertTrue(t2.is_alive(), "update_ttl must block on transaction_lock")

            release_abort.set()
            t1.join(timeout=5)
            t2.join(timeout=5)

        self.assertEqual(results["upload_exc"].status_code, 500)
        self.assertIn("ttl_exc", results)
        self.assertEqual(results["ttl_exc"].status_code, 404)
        self.assertFalse((self.tree / main.TTL_FILENAME).exists())

    def test_update_ttl_racing_with_delete_returns_404_and_does_not_resurrect_ttl(self):
        self._seed_file("victim")
        in_delete = threading.Event()
        release_delete = threading.Event()
        orig_fake = self.fake

        def pausing_run(args, **kwargs):
            res = orig_fake(args, **kwargs)
            if args[:2] == ["cvmfs_server", "transaction"]:
                in_delete.set()
                release_delete.wait(timeout=5)
            return res

        results = {}
        with mock.patch.object(main.subprocess, "run", pausing_run):
            def run_delete():
                results["delete"] = main.delete(self.repo, "victim")

            def run_ttl():
                try:
                    results["ttl"] = main.update_ttl(self.repo, "victim", ttl_s=600)
                except main.HTTPException as exc:
                    results["ttl_exc"] = exc

            t1 = threading.Thread(target=run_delete)
            t1.start()
            self.assertTrue(in_delete.wait(timeout=5))

            t2 = threading.Thread(target=run_ttl)
            t2.start()
            t2.join(timeout=0.05)
            self.assertTrue(t2.is_alive())

            release_delete.set()
            t1.join(timeout=5)
            t2.join(timeout=5)

        self.assertEqual(results["delete"]["target_name"], "victim")
        self.assertEqual(results["ttl_exc"].status_code, 404)
        self.assertEqual(json.loads((self.tree / main.TTL_FILENAME).read_text()), {})

    def test_concurrent_delete_returns_404_for_second_caller(self):
        self._seed_file("victim")
        in_delete = threading.Event()
        release_delete = threading.Event()
        orig_fake = self.fake

        def pausing_run(args, **kwargs):
            res = orig_fake(args, **kwargs)
            if args[:2] == ["cvmfs_server", "transaction"]:
                in_delete.set()
                release_delete.wait(timeout=5)
            return res

        results = {}
        with mock.patch.object(main.subprocess, "run", pausing_run):
            def run_first():
                results["first"] = main.delete(self.repo, "victim")

            def run_second():
                try:
                    results["second"] = main.delete(self.repo, "victim")
                except main.HTTPException as exc:
                    results["second_exc"] = exc

            t1 = threading.Thread(target=run_first)
            t1.start()
            self.assertTrue(in_delete.wait(timeout=5))

            t2 = threading.Thread(target=run_second)
            t2.start()
            t2.join(timeout=0.05)
            self.assertTrue(t2.is_alive())

            release_delete.set()
            t1.join(timeout=5)
            t2.join(timeout=5)

        self.assertEqual(results["first"]["target_name"], "victim")
        self.assertEqual(results["second_exc"].status_code, 404)


if __name__ == "__main__":
    unittest.main()
