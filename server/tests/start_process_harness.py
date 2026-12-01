"""One `python3 main.py …` process for test_start_revision's fresh-interpreter tests: imports main.py in this new
interpreter, fakes only the wall clock and cvmfs_server, and keeps everything else (the records, the repository's
manifest, what the nodes have seen) in files under <dir>, so nothing passes between processes but files.

    python3 start_process_harness.py <dir> <repo> <wall clock> init|serve-upload|cli-clean

Prints one JSON line: the action's HTTP status (200 when it did not raise one), the manifest's revision after it,
and the lockouts the nodes would have seen."""
import asyncio
import io
import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

directory, repo, wall, action = Path(sys.argv[1]), sys.argv[2], float(sys.argv[3]), sys.argv[4]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi import HTTPException, UploadFile  # noqa: E402

import main  # noqa: E402


class FakeTime:
    def __init__(self, now: float):
        self.wall, self.counter = now, 1_000.0

    def time(self):
        return self.wall

    def monotonic(self):
        return self.counter

    def perf_counter(self):
        return self.counter

    def sleep(self, seconds):
        self.wall += seconds
        self.counter += seconds


manifest = directory / "srv" / repo / ".cvmfspublished"
nodes = directory / "nodes.json"


def revision_of_manifest() -> int:
    return int(next(line for line in manifest.read_bytes().split(b"\n") if line.startswith(b"S"))[1:])


def fake_cvmfs_server(args, check=False, **kwargs):
    if args[:2] == ["cvmfs_server", "publish"]:
        revision, signed = int(args[args.index("-n") + 1]), int(clock.time())
        assert revision > revision_of_manifest(), "cvmfs_server publishes forward only"
        seen = json.loads(nodes.read_text()) if nodes.exists() else {"revision": 0, "timestamp": 0, "lockouts": []}
        if revision <= seen["revision"] or signed < seen["timestamp"]:
            seen["lockouts"].append([revision, signed])
        else:
            seen["revision"], seen["timestamp"] = revision, signed
        nodes.write_text(json.dumps(seen))
        manifest.write_bytes(b"Cabc\nS%d\nT%d\n--\n\x00sig\n" % (revision, signed))
    return subprocess.CompletedProcess(args, 0, "", "")


clock = FakeTime(wall)
main.time, main.REVISION_DIR, main.STORAGE_ROOT = clock, directory / "keys", directory / "srv"
main.PROCESS_START, main.notify, main.scheduler = clock.monotonic(), (lambda repo_name: None), mock.Mock()
status = 200
with mock.patch.object(main.subprocess, "run", fake_cvmfs_server):
    try:
        if action == "init":                 # the init's publishing part, after mkfs made revision 1
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_bytes(b"Cabc\nS1\nT0\n--\n\x00sig\n")
            main.publish_first_revision(repo)
        elif action == "serve-upload":       # start-server's lifespan, then one upload
            asyncio.new_event_loop().run_until_complete(
                main.fastapi_app.router.lifespan_context(main.fastapi_app).__aenter__())
            main.upload(repo, UploadFile(file=io.BytesIO(b"image"), filename=f"image-{int(wall)}"), ttl_s=3600)
        elif action == "cli-clean":          # `python3 main.py clean <repo>`: no lifespan
            main.clean(repo)
    except HTTPException as error:
        status = error.status_code
seen = json.loads(nodes.read_text()) if nodes.exists() else {"lockouts": []}
print(json.dumps({"status": status, "revision": revision_of_manifest(), "lockouts": seen["lockouts"]}))
