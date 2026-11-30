#!/bin/sh
# Start as root only long enough to pick a user, then drop to that user.
#
# By default the process runs as the owner of /data, so files stay editable by
# the person who created ./data on the host. Set PUID and PGID to choose
# explicitly. Only a root-owned /data (Docker created it) is re-owned, to the
# chosen user or the built-in gambit user (uid 10001). A folder you own is
# never re-owned.
#
# Rootless Docker or Podman: the container's root is your own unprivileged host
# user, so your ./data looks root-owned in here and re-owning it would hand it
# to a sub-uid you cannot read. That is detected from the uid map (anything
# but the identity map), and GAMBIT_ROOTLESS=1 forces it; either way Gambit
# skips the re-owning and the user switch and just runs (still as that
# unprivileged user on the host).
set -e
# Only /data is the mounted volume: anything written elsewhere is lost with
# the container, so the data folder is always /data in here.
if [ "${GAMBIT_DATA_DIR:-/data}" != "/data" ]; then
    echo "Warning: GAMBIT_DATA_DIR=$GAMBIT_DATA_DIR is ignored in Docker; using /data (the mounted volume)." >&2
fi
export GAMBIT_DATA_DIR=/data
# Regular (rootful) Docker maps the container's root to the host's root: an
# identity uid map.
identity_map=0
if [ ! -r /proc/self/uid_map ] || awk 'NR==1 && $1==0 && $2==0 && $3==4294967295 {f=1} END {exit !f}' /proc/self/uid_map; then
    identity_map=1
fi
rootless_flag=0
if [ -n "$GAMBIT_ROOTLESS" ] && [ "$GAMBIT_ROOTLESS" != "0" ]; then
    rootless_flag=1
fi
if [ "$(id -u)" = "0" ] && { [ "$rootless_flag" = "1" ] || [ "$identity_map" = "0" ]; }; then
    # The flag under rootful Docker would run Gambit as real root: refuse.
    if [ "$identity_map" = "1" ]; then
        echo "Error: GAMBIT_ROOTLESS is set, but this is not rootless Docker or Podman, so Gambit would run as real root. Unset GAMBIT_ROOTLESS." >&2
        exit 1
    fi
    mkdir -p /data
    # A user-namespace remap (Docker's userns-remap setting) looks the same as
    # rootless in the uid map, but a ./data folder owned by your normal host
    # user is not writable by the remapped root. Say so instead of failing later.
    if [ "$identity_map" = "0" ] && [ "$rootless_flag" = "0" ] && [ ! -w /data ]; then
        echo "Warning: /data is not writable in this user namespace (userns-remap or" \
             "rootless). Make ./data writable for the container's mapped root, or set" \
             "GAMBIT_ROOTLESS=1 if this is rootless Docker or Podman and the folder is yours." >&2
    fi
    chmod 700 /data 2>/dev/null || true  # other users on the host cannot list the data folder
    export HOME=/tmp
    umask 077
    exec python /app/gambit/digest.py "$@"
fi
if [ "$(id -u)" = "0" ]; then
    mkdir -p /data
    owner="$(stat -c %u /data)"
    # Plain decimal ids only, with leading zeros removed, so "00" or "+0"
    # cannot slip past the root checks below.
    normid() {
        case "$2" in
            ''|*[!0-9]*) echo "Error: $1 must be a number, got '$2'" >&2; exit 1 ;;
        esac
        n="$(printf '%s' "$2" | sed 's/^0*//')"
        [ -n "$n" ] || n=0
        if [ "${#n}" -gt 10 ] || [ "$n" -gt 4294967295 ]; then echo "Error: $1 is out of range: $2" >&2; exit 1; fi
        printf '%s' "$n"
    }
    uid="$(normid PUID "${PUID:-$owner}")"
    gid="$(normid PGID "${PGID:-$(stat -c %g /data)}")"
    if [ "$uid" = "0" ]; then
        uid=10001
        gid=10001
    fi
    if [ "$gid" = "0" ]; then
        # Never run with the root group: fall back to a group matching the uid.
        [ -n "$PGID" ] && echo "Warning: PGID=0 (root group) is not allowed; using $uid" >&2
        gid="$uid"
    fi
    if [ "$owner" = "0" ]; then
        chown -R "$uid:$gid" /data || echo "Warning: could not hand /data to $uid:$gid" >&2
    elif [ "$owner" != "$uid" ]; then
        echo "Warning: /data is owned by uid $owner but PUID is $uid. Gambit will not change" \
             "ownership; if writes fail, run: sudo chown -R $uid:$gid ./data" >&2
    fi
    if [ "$owner" = "0" ] || [ "$owner" = "$uid" ]; then
        chmod 700 /data 2>/dev/null || true  # other users on the host cannot list the data folder
    fi
    export HOME=/tmp
    umask 077
    exec setpriv --no-new-privs --reuid="$uid" --regid="$gid" --clear-groups python /app/gambit/digest.py "$@"
fi
exec python /app/gambit/digest.py "$@"
