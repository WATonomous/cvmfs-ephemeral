import json
import os
import random
import re
import shutil
import string
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock

import typer
import uvicorn
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import HTTPException, UploadFile
from fastapi.responses import FileResponse
from slugify import slugify
from typing_extensions import Annotated
from watcloud_utils.fastapi import FastAPI, WATcloudFastAPI
from watcloud_utils.logging import logger, set_up_logging
from watcloud_utils.typer import app
from docker_unpack.cli import unpack as docker_unpack

set_up_logging()

TTL_FILENAME = "ttl.json"
DEFAULT_TTL_S = 7200
# Maximum bytes a repo may store (its objects, catalogs and manifests under /srv/cvmfs/<repo>), in bytes.
# Set via MAX_REPO_SIZE_BYTES env var. 0 means no limit.
MAX_REPO_SIZE_BYTES = int(os.environ.get("MAX_REPO_SIZE_BYTES", "0"))
# Maximum number of names per repo; the soonest to expire are evicted beyond it. 0 means no limit.
MAX_NAMES = int(os.environ.get("MAX_NAMES", "60"))

PATH_BLACKLIST = [TTL_FILENAME]


STORAGE_ROOT = Path("/srv/cvmfs")  # where a repository's stored objects, catalogs and manifests live
# Clients refuse a manifest whose revision is at or below the highest they have seen, or whose timestamp is older than
# the newest they have seen. Every start creates a new repository, so each publish first records its revision and
# time on the keys volume, which outlives the pod: one file per server lifetime, so two pods at once (a forced
# deletion) can never lower what the other recorded; a start takes the maximum over all of them. The names are fixed
# and have no key suffix, so neither cvmfs_server nor clients take them for keys.
REVISION_DIR = Path("/etc/cvmfs/keys")
REVISION_PREFIX = "cvmfs-ephemeral-revision-"
LIFETIME = os.urandom(8).hex()        # this process's record file
RATCHET_WARNING_S = 3600
RECORD_LIMIT = 2 ** 53                # a value at or above it is damage: cvmfs_server takes revisions below 2^63
FIRST_PUBLISH_WAIT_S = 2              # a restart within the second of the last publish must not reuse its revision
PROCESS_START = time.monotonic()
last_revision = 0                     # the highest revision recorded or published, as this process knows it
last_timestamp = 0                    # the latest publish time recorded, as this process knows it
records_loaded = False                # each process (init-cvmfs-repo, start-server, any CLI command) loads them itself


def clock_behind_reason(seconds: int) -> str:
    """Why nothing is published: a manifest signed now would carry a timestamp older than one the nodes have seen."""
    return (f"clock_behind_last_publish: the server's clock is {seconds} s behind its last publish, and nodes refuse a "
            f"manifest older than one they have seen; publishing resumes by itself in {seconds} s, when the clock "
            f"passes it")


def read_record_file(path: Path):
    """(revision, timestamp) from one record file, or None (logged) if it cannot be read or is not one."""
    try:
        fields = dict(line.split(None, 1) for line in path.read_text().splitlines()
                      if line.strip() and not line.startswith("#"))
        revision, timestamp = int(fields["revision"]), int(fields["timestamp"])
        if not (0 <= revision < RECORD_LIMIT and 0 <= timestamp < RECORD_LIMIT):
            raise ValueError(f"out of range: revision {revision}, timestamp {timestamp}")
        return revision, timestamp
    except (OSError, UnicodeDecodeError, ValueError, KeyError) as error:
        logger.error(f"Ignoring the revision record {path}: {error!r}")
        return None


def record_files():
    try:
        return sorted(path for path in REVISION_DIR.glob(REVISION_PREFIX + "*") if not path.name.endswith(".tmp"))
    except OSError as error:
        logger.error(f"Cannot list the revision records in {REVISION_DIR} ({error}); using the clock alone")
        return []


def load_revision_records():
    """At a process's start: the maximum revision and timestamp over every lifetime's record (zeros, logged, if there
    are none), never below what this process already knows."""
    global last_revision, last_timestamp, records_loaded
    records_loaded = True
    records = [record for record in map(read_record_file, record_files()) if record is not None]
    if not records:
        logger.warning(f"No usable revision record in {REVISION_DIR}; revisions and the guard rest on the clock alone")
    last_revision = max([last_revision] + [revision for revision, _ in records])
    last_timestamp = max([last_timestamp] + [timestamp for _, timestamp in records])
    ahead = last_revision + 1 - int(time.time())
    if ahead > RATCHET_WARNING_S:
        logger.warning(f"The recorded revision is {ahead} s ahead of the clock: until the clock passes it, the record "
                       f"alone keeps nodes accepting new revisions (an earlier clock-ahead episode?)")


def write_revision_record(revision: int, timestamp: int) -> bool:
    """Atomically writes this lifetime's record; logs and returns False on failure."""
    path = REVISION_DIR / (REVISION_PREFIX + LIFETIME)
    temporary = path.with_name(path.name + ".tmp")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.write(fd, ("# cvmfs-ephemeral: a later publish must be above this revision and not before this time\n"
                          f"revision {revision}\ntimestamp {timestamp}\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, path)
        directory = os.open(REVISION_DIR, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as error:
        logger.error(f"REVISION RECORD UNWRITABLE: {path} ({error}); publishing anyway, so a start with the clock "
                     f"behind could publish a revision the nodes refuse")
        return False
    return True


def load_revision_records_once():
    """The pod runs init-cvmfs-repo and start-server as two processes, and every route is also a CLI command: whichever
    process publishes or guards first loads the records from disk; nothing is assumed from another process."""
    if not records_loaded:
        load_revision_records()


def clock_behind_last_publish() -> int:
    """Seconds the wall clock is behind the last recorded publish (0 when it is not)."""
    load_revision_records_once()
    return max(0, last_timestamp - int(time.time()))


def refuse_while_clock_behind():
    """Answers a mutation with 503 while a publish would be refused by the nodes for its timestamp."""
    behind = clock_behind_last_publish()
    if behind:
        logger.warning(f"GUARD ACTIVE, refusing a change: {clock_behind_reason(behind)}")
        raise HTTPException(status_code=503, detail=clock_behind_reason(behind),
                            headers={"Retry-After": str(behind + 1)})


def manifest_field(repo_name: str, key: bytes) -> int:
    """One numeric line of the repository's current manifest, /srv/cvmfs/<repo>/.cvmfspublished (S: its revision,
    T: the time it was signed), or 0 if it cannot be read."""
    try:
        for line in (STORAGE_ROOT / repo_name / ".cvmfspublished").read_bytes().split(b"\n"):
            if line == b"--":
                break
            if line.startswith(key):
                return int(line[1:])
    except (OSError, ValueError) as error:
        logger.error(f"Cannot read {key.decode()} from the manifest of repo `{repo_name}`: {error}")
    return 0


def published_revision(repo_name: str) -> int:
    return manifest_field(repo_name, b"S")


def publish(repo_name: str):
    """Publishes the open transaction at revision max(clock, last + 1), after recording that revision and the time
    (record first: a crash in between leaves the record above every published revision). A record that cannot be
    written is logged, never a refusal. While the clock is behind the last publish, aborts and answers 503 instead."""
    global last_revision, last_timestamp
    load_revision_records_once()
    if clock_behind_last_publish():
        subprocess.run(["cvmfs_server", "abort", repo_name, "-f"], check=False)
        refuse_while_clock_behind()
    now = int(time.time())
    revision = max(now, last_revision + 1, published_revision(repo_name) + 1)
    last_revision, last_timestamp = revision, max(last_timestamp, now)
    write_revision_record(last_revision, last_timestamp)
    subprocess.run(["cvmfs_server", "publish", "-n", str(revision), repo_name], check=True)
    # The nodes hold the manifest's own timestamp, signed at the end of the publish, so the guard must too.
    signed = manifest_field(repo_name, b"T")
    if not 0 <= signed < RECORD_LIMIT:
        logger.error(f"Ignoring the signed time {signed} of repo `{repo_name}`'s manifest: out of range")
    elif signed > last_timestamp:
        last_timestamp = signed
        write_revision_record(last_revision, last_timestamp)


def publish_first_revision(repo_name: str):
    """The start's publish, above every lifetime's record and at least FIRST_PUBLISH_WAIT_S after the process
    started. While the clock is behind the last recorded publish it publishes nothing: the server starts and refuses
    changes with the reason. Housekeeping skips a fresh repository (it has no ttl.json yet), so the first publish
    after the clock passes the recorded time is the first upload's; until then nodes keep the revision they have."""
    load_revision_records()
    if clock_behind_last_publish():
        logger.warning(f"GUARD ACTIVE, not publishing at start: {clock_behind_reason(clock_behind_last_publish())}")
        return
    time.sleep(max(0.0, PROCESS_START + FIRST_PUBLISH_WAIT_S - time.monotonic()))
    subprocess.run(["cvmfs_server", "transaction", repo_name], check=True)
    publish(repo_name)


CVMFS_ROOT = Path("/cvmfs")      # where a repository's tree is mounted (read-write during a transaction)


def is_plain_repo_name(repo_name: str) -> bool:
    """A DNS-style name, safe to join to a directory: letters, digits, dots and hyphens, not starting with a dot."""
    return re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", repo_name) is not None


def get_allocated_size(path: Path) -> int:
    """The bytes a directory tree occupies on its filesystem, as `du -s --block-size=1` counts them: allocated blocks
    of every entry, each inode once, symlinks not followed."""
    total = 0
    seen = set()
    for directory, subdirectories, files in os.walk(path):
        for name in [directory] + [os.path.join(directory, entry) for entry in subdirectories + files]:
            info = os.lstat(name)
            if (info.st_dev, info.st_ino) not in seen:
                seen.add((info.st_dev, info.st_ino))
                total += info.st_blocks * 512
    return total


def get_stored_size(repo_name: str) -> int:
    """What the repository physically stores: CVMFS keeps each distinct file once, however many images contain it."""
    return get_allocated_size(STORAGE_ROOT / repo_name)


def eviction_order(ttl_obj: dict, keep: str) -> list:
    """The names to evict first: soonest to expire first, never `keep` (the upload that was just published)."""
    return sorted((name for name in ttl_obj if name != keep), key=lambda name: ttl_obj[name]["expires_at"])


def collect_garbage(repo_name: str):
    """Free the objects of removed names now. Garbage collection keeps the current and the previous revision, so an
    empty publish first moves the previous revision past the removal. Must be called with the transaction lock held."""
    subprocess.run(["cvmfs_server", "transaction", repo_name], check=True)
    publish(repo_name)
    subprocess.run(["cvmfs_server", "gc", "-r", "0", "-f", repo_name], check=True)


def evict_until_within_limits(repo_name: str, max_size: int, max_names: int, keep: str) -> int:
    """
    After an upload is published: while the repository stores more than max_size bytes or holds more than max_names
    names (0: no limit), evict the name soonest to expire (never `keep`), one per publish, measuring again after each.
    Over the byte limit, what earlier removals left is freed first. Eviction goes on until both limits hold: the byte
    limit bounds the pod's memory, and the name limit bounds how many evictions one upload can need.
    Must be called with the transaction lock held, outside a transaction.
    """
    ttl_path = CVMFS_ROOT / repo_name / TTL_FILENAME

    def names() -> dict:
        return json.loads(ttl_path.read_text()) if ttl_path.exists() else {}

    def over(stored: int, count: int) -> bool:
        return (max_size > 0 and stored > max_size) or (max_names > 0 and count > max_names)

    stored = get_stored_size(repo_name)
    if not over(stored, len(names())):
        return 0
    if max_size > 0 and stored > max_size:
        collect_garbage(repo_name)
        stored = get_stored_size(repo_name)
    evicted = 0
    while over(stored, len(names())):
        ttl_obj = names()
        candidates = eviction_order(ttl_obj, keep)
        if not candidates:
            logger.warning(f"Repo `{repo_name}` stores {stored} bytes in {len(ttl_obj)} names, over its limits "
                           f"({max_size} bytes, {max_names} names), with nothing left to evict")
            break
        target_name = candidates[0]
        subprocess.run(["cvmfs_server", "transaction", repo_name], check=True)
        try:
            target_path = CVMFS_ROOT / repo_name / target_name
            if target_path.is_dir():
                shutil.rmtree(target_path)
            elif target_path.exists():
                target_path.unlink()
            del ttl_obj[target_name]
            ttl_path.write_text(json.dumps(ttl_obj))
        except Exception:
            subprocess.run(["cvmfs_server", "abort", repo_name, "-f"], check=False)
            raise
        publish(repo_name)
        notify(repo_name)
        collect_garbage(repo_name)
        evicted += 1
        before, stored = stored, get_stored_size(repo_name)
        logger.info(f"Evicted `{target_name}` from repo `{repo_name}`: stored {before} -> {stored} bytes, "
                    f"{len(ttl_obj)} names (limits {max_size} bytes, {max_names} names)")
    return evicted

@app.command()
def init_cvmfs_repo(
    repo_name: Annotated[str, typer.Argument(help="Name of the CVMFS repo. CVMFS requires this to be an FQDN.")],
    volatile: Annotated[bool, typer.Option(help="Whether the repo is volatile or not. If True, the repo will be created (cvmfs_server mkfs) with the -v flag.")] = True, # CVMFS default: False
    enable_garbage_collection: Annotated[bool, typer.Option(help="Whether to enable garbage collection for the repo.")] = True, # CVMFS default: False
    disable_auto_tag: Annotated[bool, typer.Option(help="Whether to disable auto-tagging for the repo.")] = True, # CVMFS default: False
    compression_algorithm: Annotated[str, typer.Option(help="Compression algorithm to use for the repo.")] = "none", # CVMFS default: zlib
    file_mbyte_limit: Annotated[int, typer.Option(help="Maximum file size in MiB that can be uploaded to the repo.")] = 4096, # CVMFS default: 1024
    repository_ttl_s: Annotated[int, typer.Option(help="Default polling period in seconds for the repo. Minimum 60. (CVMFS_REPOSITORY_TTL)")] = 60, # CVMFS default: 240
    use_file_chunking: Annotated[bool, typer.Option(help="Whether to use file chunking for large files. (CVMFS_USE_FILE_CHUNKING)")] = True, # CVMFS default: True
    # cvmfs default chunk config: https://github.com/cvmfs/cvmfs/blob/8693075ddd160534ae6aa0407df09aaa3360f5aa/cvmfs/swissknife_sync.h#L19-L21
    min_file_chunk_size: Annotated[int, typer.Option(help="Minimum file chunk size in bytes. Only applicable if use_file_chunking is True. (CVMFS_MIN_CHUNK_SIZE)")] = 64*1024*1024, # CVMFS default: 4*1024*1024
    avg_file_chunk_size: Annotated[int, typer.Option(help="Average file chunk size in bytes. Only applicable if use_file_chunking is True. (CVMFS_AVG_CHUNK_SIZE)")] = 128*1024*1024, # CVMFS default: 8*1024*1024
    max_file_chunk_size: Annotated[int, typer.Option(help="Maximum file chunk size in bytes. Only applicable if use_file_chunking is True. (CVMFS_MAX_CHUNK_SIZE)")] = 256*1024*1024, # CVMFS default: 16*1024*1024
):
    """
    Initialize a CVMFS repo.

    Docs: https://cvmfs.readthedocs.io/en/stable/cpt-repo.html
    """
    if not is_plain_repo_name(repo_name):
        sys.exit(f"Refusing to start: repo name {repo_name!r} is not a plain DNS-style name (letters, digits, dots and "
                 "hyphens, not starting with a dot); paths under /srv/cvmfs and /cvmfs are built from it")
    print(f"Initializing CVMFS repo: {repo_name}")

    repo_config_path = Path(f"/etc/cvmfs/repositories.d/{repo_name}/server.conf")
    if repo_config_path.exists():
        sys.exit(f"Repo is already initialized: {repo_name}")

    # Make apache2 serve cvmfs repos
    Path("/srv/cvmfs").mkdir(parents=True, exist_ok=True)
    if not Path("/var/www/cvmfs").exists():
        Path("/var/www/cvmfs").symlink_to("/srv/cvmfs")

    # Enable apache2 modules
    res = subprocess.run(["a2enmod", "headers", "expires", "proxy", "proxy_http"], check=True)
    if res.returncode != 0:
        sys.exit(f"Failed to enable apache2 modules (exit code: {res.returncode})")

    # Start apache2 service
    res = subprocess.run(["service", "apache2", "start"], check=True)
    if res.returncode != 0:
        sys.exit(f"Failed to start apache2 service (exit code: {res.returncode})")

    # Clean the spool directory that may be left over from previous runs.
    # If we don't clean this, cvmfs_server mkfs will fail with error:
    # "<repo_name> is not based on the newest published revision"
    shutil.rmtree(f"/var/spool/cvmfs/{repo_name}", ignore_errors=True)

    # Remove the objects a previous container of this pod left in /srv/cvmfs/<repo_name> (an in-memory volume that
    # survives a container restart): the new repository cannot reach them, and they would count against the size limit.
    shutil.rmtree(STORAGE_ROOT / repo_name, ignore_errors=True)

    # Run cvmfs_server mkfs
    res = subprocess.run(
        ["cvmfs_server", "mkfs", "-o", "root", "-Z", compression_algorithm]
        + (["-v"] if volatile else []) 
        + (["-z"] if enable_garbage_collection else [])
        + (["-g"] if disable_auto_tag else [])
        + [repo_name],
        check=True
    )
    if res.returncode != 0:
        sys.exit(f"Failed to run cvmfs_server mkfs (exit code: {res.returncode})")

    # Populate repo configuration
    with open(repo_config_path, "a") as f:
        f.write("\n")
        f.write(f"CVMFS_FILE_MBYTE_LIMIT={file_mbyte_limit}\n")
        f.write(f"CVMFS_REPOSITORY_TTL={repository_ttl_s}\n")
        f.write(f"CVMFS_USE_FILE_CHUNKING={'true' if use_file_chunking else 'false'}\n")
        f.write(f"CVMFS_MIN_CHUNK_SIZE={min_file_chunk_size}\n")
        f.write(f"CVMFS_AVG_CHUNK_SIZE={avg_file_chunk_size}\n")
        f.write(f"CVMFS_MAX_CHUNK_SIZE={max_file_chunk_size}\n")

    # Make the public key and certificate available via HTTP
    # Useful for clients and publishers:
    # https://cvmfs.readthedocs.io/en/stable/cpt-repository-gateway.html#example-procedure
    Path("/var/www/html/cvmfs-meta").mkdir(parents=True, exist_ok=True)
    Path(f"/var/www/html/cvmfs-meta/{repo_name}.pub").symlink_to(f"/etc/cvmfs/keys/{repo_name}.pub")
    Path(f"/var/www/html/cvmfs-meta/{repo_name}.crt").symlink_to(f"/etc/cvmfs/keys/{repo_name}.crt")

    # Configure cvmfs-gateway
    gateway_key_path = Path(f"/etc/cvmfs/keys/{repo_name}.gw")
    if gateway_key_path.exists():
        print(f"Gateway key already exists for repo: {repo_name}. Reusing the existing key.")
    else:
        print(f"Generating gateway key for repo: {repo_name}")
        gateway_key_name = slugify(f"{repo_name}_root")
        gateway_key = ''.join(random.choices(string.ascii_uppercase + string.digits, k=32))
        # generate a random string
        gateway_key_path.write_text(f"plain_text {gateway_key_name} {gateway_key}")

    gateway_repo_config_path = Path("/etc/cvmfs/gateway/repo.json")
    gateway_repo_config = json.loads(gateway_repo_config_path.read_text())
    gateway_repo_config["repos"].append(repo_name)
    gateway_repo_config_path.write_text(json.dumps(gateway_repo_config, indent=4))

    # Restart cvmfs-gateway
    res = subprocess.run(["service", "cvmfs-gateway", "restart"], check=True)
    if res.returncode != 0:
        sys.exit(f"Failed to restart cvmfs-gateway service (exit code: {res.returncode})")

    # A fresh repository starts at revision 1; jump above anything clients may have seen.
    publish_first_revision(repo_name)

    print(f"Successfully initialized CVMFS repo: {repo_name}")
    print(f"The public key is available via HTTP at GET /cvmfs-meta/{repo_name}.pub")

@asynccontextmanager
async def fastapi_lifespan(app: FastAPI):
    """
    This function wraps the FastAPI app in a lifespan context manager.
    i.e. it allows us to run code when the app starts and stops.
    """
    try:
        load_revision_records()     # this process's own view of the records, before any route or job publishes
        scheduler.start()
        # Run housekeeping every minute
        scheduler.add_job(housekeeping, CronTrigger.from_crontab("* * * * *"))
        # Run resign_whitelist daily
        scheduler.add_job(resign_whitelist, CronTrigger.from_crontab("0 0 * * *"))
        yield
    finally:
        scheduler.shutdown()

scheduler = BackgroundScheduler()
fastapi_app = WATcloudFastAPI(logger=logger, lifespan=fastapi_lifespan)
transaction_lock = Lock()

@fastapi_app.post("/repos/{repo_name}")
def upload(
    repo_name: str,
    file: UploadFile,
    unpack: bool = False,
    overwrite: bool = False,
    ttl_s: int = DEFAULT_TTL_S
):
    logger.info(f"Uploading file: {file.filename} (content_type: {file.content_type}, ttl_s: {ttl_s}) to repo: {repo_name}")

    if file.filename in PATH_BLACKLIST:
        raise HTTPException(status_code=400, detail=f"Filename {file.filename} is not allowed")

    # check if repo exists
    if not Path(f"/cvmfs/{repo_name}").exists():
        raise HTTPException(status_code=404, detail=f"Repo {repo_name} does not exist")

    dest = Path(f"/cvmfs/{repo_name}/{file.filename}")
    if not overwrite and dest.exists():
        raise HTTPException(status_code=409, detail=f"File {file.filename} already exists")

    expires_at = time.time() + ttl_s
    ttl_path = Path(f"/cvmfs/{repo_name}/{TTL_FILENAME}")

    refuse_while_clock_behind()
    with transaction_lock:
        # start transaction
        subprocess.run(["cvmfs_server", "transaction", repo_name], check=True)

        try:
            # Remove existing file
            if dest.exists():
                if dest.is_dir():
                    shutil.rmtree(dest)
                else:
                    dest.unlink()

            upload_start = time.perf_counter()

            if unpack:
                docker_unpack(file.file, dest)
                # Its own nested catalog: the root catalog, which every client downloads on every publish, stays small
                # however many images the repository holds, and a client loads an image's catalog only to read it.
                (dest / ".cvmfscatalog").touch()
            else:
                # Upload file
                with dest.open("wb") as f:
                    f.write(file.file.read())

            upload_end = time.perf_counter()

            # Update TTL
            ttl_obj = json.loads(ttl_path.read_text()) if ttl_path.exists() else {}
            ttl_obj[file.filename] = {"expires_at": expires_at}
            ttl_path.write_text(json.dumps(ttl_obj))

            logger.info(f"Uploaded file: {file.filename} (content_type: {file.content_type}). Took {upload_end - upload_start:.2f}s")
        except Exception as e:
            logger.error(f"Failed to upload file: {file.filename} (content_type: {file.content_type})")
            logger.exception(e)
            # abort transaction
            subprocess.run(["cvmfs_server", "abort", repo_name, "-f"], check=True)
            raise HTTPException(status_code=500, detail="Failed to upload file")

        # publish transaction
        publish_start = time.perf_counter()
        publish(repo_name)
        publish_end = time.perf_counter()

        logger.info(f"Published transaction for repo: {repo_name} with file: {file.filename} (content_type: {file.content_type}). Took {publish_end - publish_start:.2f}s. Expires at: {expires_at}")

        notify(repo_name)

        # Evict the names soonest to expire while the repository is over its size or name limit. The upload is
        # already published, so a failure here is logged and the upload still succeeds.
        if MAX_REPO_SIZE_BYTES > 0 or MAX_NAMES > 0:
            try:
                evicted = evict_until_within_limits(repo_name, MAX_REPO_SIZE_BYTES, MAX_NAMES, keep=file.filename)
                if evicted > 0:
                    logger.info(f"Evicted {evicted} file(s) from repo `{repo_name}` to stay within {MAX_REPO_SIZE_BYTES / 1024 / 1024 / 1024:.1f} GiB and {MAX_NAMES} names")
            except Exception as e:
                logger.error(f"Failed to evict from repo `{repo_name}` after uploading {file.filename}")
                logger.exception(e)
                subprocess.run(["cvmfs_server", "abort", repo_name, "-f"], check=False)

    return {
        "filename": file.filename,
        "content_type": file.content_type,
        "expires_at": expires_at,
        "upload_time_s": upload_end - upload_start,
        "publish_time_s": publish_end - publish_start,
    }

@app.command()
@fastapi_app.post("/repos/{repo_name}/{file_name}/ttl")
def update_ttl(repo_name: str, file_name: str, ttl_s: int):
    logger.info(f"Updating TTL for file: {file_name} in repo: {repo_name}")

    if file_name in PATH_BLACKLIST:
        raise HTTPException(status_code=400, detail=f"Filename {file_name} is not allowed")

    file_path = Path(f"/cvmfs/{repo_name}/{file_name}")
    if not file_path.exists():
        raise HTTPException(status_code=404, detail=f"File {file_name} does not exist in repo {repo_name}")

    ttl_path = Path(f"/cvmfs/{repo_name}/{TTL_FILENAME}")

    refuse_while_clock_behind()
    with transaction_lock:
        # start transaction
        subprocess.run(["cvmfs_server", "transaction", repo_name], check=True)

        try:
            # Update TTL
            ttl_obj = json.loads(ttl_path.read_text())
            ttl_obj[file_name] = {"expires_at": time.time() + ttl_s}
            ttl_path.write_text(json.dumps(ttl_obj))

            logger.info(f"Updated TTL for file: {file_name} in repo: {repo_name}")
        except Exception as e:
            logger.error(f"Failed to update TTL for file: {file_name} in repo: {repo_name}")
            logger.exception(e)
            # abort transaction
            subprocess.run(["cvmfs_server", "abort", repo_name, "-f"], check=True)
            raise HTTPException(status_code=500, detail=f"Failed to update TTL for file: {file_name}: {e}")

        # publish transaction
        publish(repo_name)
        notify(repo_name)

    return {"filename": file_name, "ttl_s": ttl_s}


@app.command()
@fastapi_app.get("/repos/{repo_name}/{file_name}")
def download(repo_name: str, file_name: str):
    logger.info(f"Downloading file: {file_name} from repo: {repo_name}")

    file_path = Path(f"/cvmfs/{repo_name}/{file_name}")
    if not file_path.exists():
        raise HTTPException(status_code=404, detail=f"File {file_name} does not exist in repo {repo_name}")

    return FileResponse(file_path)

@app.command()
@fastapi_app.get("/repos/{repo_name}")
def list_files(repo_name: str):
    logger.info(f"Listing files in repo: {repo_name}")

    repo_path = Path(f"/cvmfs/{repo_name}")
    if not repo_path.exists():
        raise HTTPException(status_code=404, detail=f"Repo {repo_name} does not exist")

    return {"files": [file.name for file in repo_path.iterdir() if file.is_file()]}

@app.command()
@fastapi_app.delete("/repos/{repo_name}/{target_name}")
def delete(repo_name: str, target_name: str):
    logger.info(f"Deleting target: `{target_name}` from repo: `{repo_name}`")

    if target_name in PATH_BLACKLIST:
        raise HTTPException(status_code=400, detail=f"Target `{target_name}` is not allowed")

    target_path = Path(f"/cvmfs/{repo_name}/{target_name}")
    if not target_path.exists():
        raise HTTPException(status_code=404, detail=f"File {target_name} does not exist in repo {repo_name}")

    ttl_path = Path(f"/cvmfs/{repo_name}/{TTL_FILENAME}")

    refuse_while_clock_behind()
    with transaction_lock:
        # start transaction
        subprocess.run(["cvmfs_server", "transaction", repo_name], check=True)

        try:
            # Remove target
            if target_path.is_dir():
                shutil.rmtree(target_path)
            else:
                target_path.unlink()

            # Update TTL
            ttl_obj = json.loads(ttl_path.read_text())
            del ttl_obj[target_name]
            ttl_path.write_text(json.dumps(ttl_obj))

            logger.info(f"Deleted file: {target_name} from repo: {repo_name}")
        except Exception as e:
            logger.error(f"Failed to delete file: {target_name} from repo: {repo_name}")
            logger.exception(e)
            # abort transaction
            subprocess.run(["cvmfs_server", "abort", repo_name, "-f"], check=True)
            raise HTTPException(status_code=500, detail="Failed to delete file")

        # publish transaction
        publish(repo_name)
        notify(repo_name)

    return {"target_name": target_name}

@app.command()
@fastapi_app.post("/repos/{repo_name}/clean")
def clean(repo_name: str):
    """
    Clean up expired files in the repo.
    """
    logger.info(f"Cleaning up expired files in repo: {repo_name}")

    ttl_path = Path(f"/cvmfs/{repo_name}/{TTL_FILENAME}")
    if not ttl_path.exists():
        logger.info(f"No TTL file found in repo: {repo_name}. Skipping clean up.")
        return {"message": "No TTL file found. Skipping clean up."}

    behind = clock_behind_last_publish()
    if behind:
        logger.warning(f"GUARD ACTIVE, skipping the clean-up publish: {clock_behind_reason(behind)}")
        return {"message": f"Skipped: {clock_behind_reason(behind)}"}

    cleaned = 0
    orphans_cleaned = 0
    errors = 0

    with transaction_lock:
        # start transaction
        subprocess.run(["cvmfs_server", "transaction", repo_name], check=True)

        try:
            ttl_obj = json.loads(ttl_path.read_text())

            # Clean up expired entries tracked in ttl.json
            for target_name, ttl in ttl_obj.copy().items():
                if ttl["expires_at"] < time.time():
                    target_path = Path(f"/cvmfs/{repo_name}/{target_name}")
                    if target_path.exists():
                        if target_path.is_dir():
                            shutil.rmtree(target_path)
                        else:
                            target_path.unlink()
                        cleaned += 1
                    else:
                        logger.warning(f"Trying to clean up non-existent target: `{target_name}` in repo: `{repo_name}`")
                        errors += 1
                    del ttl_obj[target_name]

            # Clean up orphaned entries (on disk but not in ttl.json).
            # These can accumulate if ttl.json is reset (e.g. after a pod
            # restart) while the CVMFS catalog still contains old directories.
            repo_path = Path(f"/cvmfs/{repo_name}")
            for entry in repo_path.iterdir():
                if entry.name in PATH_BLACKLIST:
                    continue
                if entry.name.startswith("."):
                    continue
                if entry.name not in ttl_obj:
                    logger.info(f"Removing orphaned entry `{entry.name}` from repo `{repo_name}` (not tracked in {TTL_FILENAME})")
                    if entry.is_dir():
                        shutil.rmtree(entry)
                    else:
                        entry.unlink()
                    orphans_cleaned += 1

            ttl_path.write_text(json.dumps(ttl_obj))

            logger.info(f"Cleaned up expired files in repo: {repo_name}")
        except Exception as e:
            logger.error(f"Failed to clean up expired files in repo: {repo_name}")
            logger.exception(e)
            # abort transaction
            subprocess.run(["cvmfs_server", "abort", repo_name, "-f"], check=True)
            raise HTTPException(status_code=500, detail=f"Failed to clean up expired files: {e}")

        # publish transaction
        publish(repo_name)
        notify(repo_name)

    msg = f"Cleaned up {cleaned} expired files and {orphans_cleaned} orphaned entries in repo: {repo_name}. Errors: {errors}"
    logger.info(msg)

    return {"message": msg}

@app.command()
@fastapi_app.post("/repos/{repo_name}/notify")
def notify(repo_name: str):
    """
    Use cvmfs-gateway to notify clients about changes in the repo.
    """
    logger.info(f"Notifying clients about changes in repo: {repo_name}")

    if not Path(f"/cvmfs/{repo_name}").exists():
        raise HTTPException(status_code=404, detail=f"Repo {repo_name} does not exist")

    subprocess.run(
        [
            "cvmfs_swissknife",
            "notify",
            # publish
            "-p",
            # notification server URL
            "-u",
            "http://localhost:4929/api/v1",
            # URL of the repository
            "-r",
            f"http://localhost/cvmfs/{repo_name}",
        ],
        check=True,
    )

    return {"message": f"Notified clients about changes in repo {repo_name}"}


@app.command()
@fastapi_app.post("/gc")
def gc():
    """
    Perform garbage collection on all repos.
    """
    with transaction_lock:
        logger.info("Running garbage collection")
        gc_start = time.perf_counter()
        subprocess.run(["cvmfs_server", "gc", "-r", "0", "-f"], check=True)
        gc_end = time.perf_counter()

        logger.info(f"Garbage collection completed. Took {gc_end - gc_start:.2f}s")
        return {"message": "Garbage collection completed", "gc_time_s": gc_end - gc_start}

@app.command()
@fastapi_app.post("/housekeeping")
def housekeeping():
    """
    Clean all repos and perform garbage collection.
    """
    logger.info("Running housekeeping")
    housekeeping_start = time.perf_counter()
    for repo_path in Path("/cvmfs").iterdir():
        if repo_path.is_dir():
            repo_name = repo_path.name
            clean(repo_name)
    gc()
    housekeeping_end = time.perf_counter()

    logger.info(f"Housekeeping completed. Took {housekeeping_end - housekeeping_start:.2f}s")
    return {"message": "Housekeeping completed", "housekeeping_time_s": housekeeping_end - housekeeping_start}

@app.command()
@fastapi_app.post("/resign")
def resign_whitelist():
    """
    Function to run the cvmfs_server resign command.
    """
    logger.info("Running cvmfs_server resign")
    subprocess.run(["cvmfs_server", "resign"], check=True)
    return {"message": "cvmfs_server resign completed successfully"}

@app.command()
def start_server(port: int = 81):
    uvicorn.run(fastapi_app, host="0.0.0.0", port=port)


if __name__ == "__main__":
    app()
