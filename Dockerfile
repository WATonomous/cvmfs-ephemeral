# MARK: server
# The fallback is today's server plus one change: production's image (the digest infra-config pinned before the
# content-addressed server), byte for byte, with the new main.py. A rebuild from source would not reproduce
# production: its apt and pip installs are unpinned, so a build today gets other CVMFS and Python versions.
# server/tests/check-image.sh checks that the result differs from production only in /app/main.py.
FROM ghcr.io/watonomous/cvmfs-ephemeral@sha256:a85e87f7accb695f3691048589e4a9144bdadda964968c5aa734a7390fcb31f9 AS server

# Production's main.py is root:root 444. --chmod needs BuildKit, which not every builder here has, so the copy is
# root:root 644; the server runs as root, for which the two modes are the same.
COPY --chown=root:root server/src/main.py /app/main.py
