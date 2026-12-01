#!/bin/bash
# check-image-negatives.sh <image ID>: check-image.sh must pass the given fallback image and fail each image that is
# not production's plus this main.py: production itself, and three built here on production with one added layer
# that also changes something else (cvmfs_server edited, a sitecustomize.py added, a file deleted by a whiteout), and
# two whose layer has the right names but other metadata (app/ mode 777, main.py a symlink).
# The tampered images are removed afterwards. Exits non-zero unless every expectation holds.
set -o pipefail -o errexit -o nounset
fallback="$1"
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
production=ghcr.io/watonomous/cvmfs-ephemeral@sha256:a85e87f7accb695f3691048589e4a9144bdadda964968c5aa734a7390fcb31f9
work=$(mktemp -d)
built=()
cleanup() {
    rm -rf "$work"
    for id in "${built[@]+"${built[@]}"}"; do docker rmi -f "$id" >/dev/null 2>&1 || true; done
}
trap cleanup EXIT
wrong=0
expect() {  # expect pass|fail <description> <image ID>
    if bash "$here/check-image.sh" "$3" >"$work/out" 2>&1; then result=pass; else result=fail; fi
    if [ "$result" = "$1" ]; then echo "ok   $2: check $result"; else echo "WRONG $2: check $result"; wrong=$((wrong + 1)); fi
    grep -E "^(FAIL|added layer)" "$work/out" | sed 's/^/       /' | cut -c1-150
}
tampered() {  # tampered <name> <files to add as path=source...>: production plus one ADD layer; prints its image ID
    local dir="$work/$1"
    shift
    mkdir -p "$dir/root/app"
    cp "$repo/server/src/main.py" "$dir/root/app/main.py"
    chmod 755 "$dir/root/app"
    chmod 644 "$dir/root/app/main.py"
    [ -z "${APP_MODE:-}" ] || chmod "$APP_MODE" "$dir/root/app"
    if [ -n "${MAIN_PY_AS_SYMLINK:-}" ]; then        # the same two names; main.py a link into the image
        rm "$dir/root/app/main.py"
        ln -s /usr/lib/os-release "$dir/root/app/main.py"
    fi
    for pair in "$@"; do
        mkdir -p "$dir/root/$(dirname "${pair%%=*}")"
        cp "${pair#*=}" "$dir/root/${pair%%=*}"
    done
    python3 - "$dir/root" "$dir/bundle.tar" <<'PY'
import sys, tarfile
def as_root(info):
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    return info
with tarfile.open(sys.argv[2], "w") as bundle:
    bundle.add(sys.argv[1], arcname=".", filter=as_root)
PY
    printf 'FROM %s\nADD bundle.tar /\n' "$production" > "$dir/Dockerfile"
    DOCKER_BUILDKIT=0 docker build -q --platform linux/amd64 "$dir" 2>/dev/null | tail -1
}

expect pass "the fallback image" "$fallback"
expect fail "production's image, untouched" "$(docker image inspect --format '{{.Id}}' "$production")"
container=$(docker create --platform linux/amd64 "$production")
docker cp "$container:/usr/bin/cvmfs_server" "$work/cvmfs_server" >/dev/null
docker rm "$container" >/dev/null
mkdir "$work/sources"
mv "$work/cvmfs_server" "$work/sources/cvmfs_server"
printf '\n# changed\n' >> "$work/sources/cvmfs_server"
printf 'import os\n' > "$work/sources/sitecustomize.py"
: > "$work/sources/whiteout"
id=$(tampered edited "usr/bin/cvmfs_server=$work/sources/cvmfs_server"); built+=("$id")
expect fail "main.py plus an edited /usr/bin/cvmfs_server in the same layer" "$id"
id=$(tampered sitecustomize "usr/local/lib/python3.10/dist-packages/sitecustomize.py=$work/sources/sitecustomize.py"); built+=("$id")
expect fail "main.py plus a sitecustomize.py in the same layer" "$id"
id=$(tampered whiteout "etc/init.d/.wh.cvmfs-gateway=$work/sources/whiteout"); built+=("$id")
expect fail "main.py plus a whiteout of /etc/init.d/cvmfs-gateway in the same layer" "$id"
id=$(APP_MODE=777 tampered mode777); built+=("$id")
expect fail "app/ with mode 777, nothing else changed" "$id"
id=$(MAIN_PY_AS_SYMLINK=1 tampered symlink); built+=("$id")
expect fail "app/main.py as a symlink, the same two names" "$id"
echo "$wrong wrong"
exit "$wrong"
