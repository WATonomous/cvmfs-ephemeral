#!/bin/bash
# check-image.sh <image ID>: the fallback image must be production's image plus the new /app/main.py and nothing else:
# production's layers below exactly one added layer that holds only app/ and app/main.py (any other entry, a whiteout
# included, fails), main.py equal to this branch's file, the same CVMFS and gateway packages (2.13.3), the same Python
# packages, the same command and working directory, and both entries of that layer exactly as the genuine COPY
# makes them (directory 0755, regular file 0644, 0:0, no extended attributes). It takes the image by
# ID (sha256:...), not by a tag that can move. Prints one line per check and exits non-zero if any fails. Works under
# emulation on arm64 (it only reads files).
set -o pipefail -o errexit -o nounset
image="$1"
if ! [[ "$image" =~ ^sha256:[0-9a-f]{64}$ ]] || [ "$(docker image inspect --format '{{.Id}}' "$image")" != "$image" ]; then
    echo "usage: check-image.sh sha256:<image ID> (an image ID present locally, not a tag)" >&2
    exit 2
fi
echo "image $image"
production=ghcr.io/watonomous/cvmfs-ephemeral@sha256:a85e87f7accb695f3691048589e4a9144bdadda964968c5aa734a7390fcb31f9
cvmfs_version=2.13.3+ubuntu22.04
repo=$(cd "$(dirname "$0")/../.." && pwd)
failures=0
check() {  # check <description> <command...>
    if "${@:2}" >/dev/null 2>&1; then echo "ok   $1"; else echo "FAIL $1"; failures=$((failures + 1)); fi
}
in_image() {  # in_image <image> <shell command>
    docker run --rm --platform linux/amd64 --entrypoint sh "$1" -c "$2" 2>/dev/null
}
docker image inspect "$production" >/dev/null 2>&1 || docker pull --platform linux/amd64 "$production" >/dev/null
sha256_of() { if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1; }
layers() { docker image inspect --format '{{range .RootFS.Layers}}{{println .}}{{end}}' "$1" | sed '/^$/d'; }
production_layers=$(layers "$production")
image_layers=$(layers "$image")

check "production's layers are the image's layers, plus exactly one" \
    test "$(printf '%s\n' "$image_layers" | sed '$d')" = "$production_layers"
check "command, entrypoint, working directory and environment are production's" \
    test "$(docker image inspect --format '{{json .Config.Cmd}} {{json .Config.Entrypoint}} {{.Config.WorkingDir}} {{json .Config.Env}}' "$image")" \
       = "$(docker image inspect --format '{{json .Config.Cmd}} {{json .Config.Entrypoint}} {{.Config.WorkingDir}} {{json .Config.Env}}' "$production")"
for package in cvmfs cvmfs-server cvmfs-gateway cvmfs-libs cvmfs-fuse3; do
    check "$package is production's $cvmfs_version" \
        test "$(in_image "$image" "dpkg-query -W -f '\${Version}' $package")" = "$cvmfs_version"
done
read_added_layer() {  # the top layer's entries, one per line (whiteouts keep their .wh. names), then "sha256 <main.py>"
    local work
    work=$(mktemp -d)
    docker image save "$image" -o "$work/image.tar"
    python3 - "$work/image.tar" <<'PY'
import hashlib, json, sys, tarfile
with tarfile.open(sys.argv[1]) as image:
    top = json.load(image.extractfile("manifest.json"))[0]["Layers"][-1]
    with tarfile.open(fileobj=image.extractfile(top)) as layer:
        digest = "none"
        for member in layer:
            kind = "dir" if member.isdir() else "file" if member.isreg() else "symlink" if member.issym() \
                else "hardlink" if member.islnk() else "other"
            xattrs = ",".join(key for key in member.pax_headers if "xattr" in key.lower()) or "-"
            print(f"{member.name.rstrip('/')}{'/' if member.isdir() else ''} {kind} {member.mode & 0o7777:04o} "
                  f"{member.uid}:{member.gid} {xattrs}")
            if member.name == "app/main.py" and member.isreg():
                digest = hashlib.sha256(layer.extractfile(member).read()).hexdigest()
        print("sha256 " + digest)
PY
    rm -rf "$work"
}
added=$(read_added_layer)
listing=$(echo "$added" | { grep -v '^sha256 ' || true; } | sort)
added_main_py=$(echo "$added" | sed -n 's/^sha256 //p')
echo "added layer: $(echo "$listing" | tr '\n' ';')"
# What the genuine build's COPY produces: the directory 0755 and the regular file 0644, both 0:0, no extended
# attributes; a link, a device, another mode (setuid included) or owner fails.
check "the added layer holds app/ and app/main.py and nothing else (no other file, no whiteout)" \
    test "$(echo "$listing" | cut -d' ' -f1)" = "$(printf 'app/\napp/main.py')"
check "its entries are a directory 0755 and a regular file 0644, owned 0:0, with no extended attributes" \
    test "$listing" = "$(printf 'app/ dir 0755 0:0 -\napp/main.py file 0644 0:0 -')"
check "main.py in the added layer is this branch's server/src/main.py" \
    test "$added_main_py" = "$(sha256_of "$repo/server/src/main.py")"
check "the Python packages are production's" \
    test "$(in_image "$image" "python3 -m pip freeze")" = "$(in_image "$production" "python3 -m pip freeze")"
check "/app/main.py is this repository's server/src/main.py" \
    test "$(in_image "$image" "sha256sum /app/main.py" | cut -d' ' -f1)" = "$(sha256_of "$repo/server/src/main.py")"
check "/app/main.py has production's owner, and mode 644 (production's 444 needs BuildKit; root reads both)" \
    test "$(in_image "$image" "stat -c '%U:%G %a' /app/main.py")" = "root:root 644"
check "nothing else in /app" test "$(in_image "$image" "ls -A /app")" = "main.py"

echo "$failures failed"
exit "$failures"
