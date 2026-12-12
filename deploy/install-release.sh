#!/usr/bin/env bash
# Install just the CLI. No Compose operations and no scheduled tasks.
set -euo pipefail
umask 077
if [[ $# != 1 || ! $1 =~ ^[A-Za-z0-9_][a-zA-Z0-9_.@-]*$ ]]; then
    echo "Usage: $0 SSH_HOST" >&2
    exit 2
fi
src=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d "${TMPDIR:-/tmp}/sub2api-installer.XXXXXXXX")
trap 'rm -rf "$work"' EXIT
mkdir "$work/src"
cp "$src/release.py" "$work/src/__main__.py"
cp "$src/release_oci.py" "$work/src/"
python3 -m zipapp "$work/src" -p '/usr/bin/python3 -I' -o "$work/release"
python3 -I "$work/release" --help >/dev/null
checksum=$(shasum -a 256 "$work/release" | awk '{print $1}')
ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes "$1" "expected=$checksum"'
    set -eu
    umask 077
    test "$(id -u)" = 0
    dir=/opt/sub2api-release
    dst=/usr/local/sbin/sub2api-release
    test ! -L "$dir"
    if [ ! -d "$dir" ]; then mkdir -m 700 "$dir"; fi
    test "$(stat -c %u:%a "$dir")" = 0:700
    exec 9>>"$dir/release.lock"
    flock -n 9
    test ! -e "$dir/pending.json"
    test ! -L "$dst"
    if [ -e "$dst" ]; then
        test -f "$dir/installed.sha256"
        sha256sum -c "$dir/installed.sha256" >/dev/null
    fi
    package=$(mktemp /usr/local/sbin/.sub2api-release.XXXXXXXX)
    trap "rm -f \"$package\"" EXIT
    cat >"$package"
    printf "%s  %s\n" "$expected" "$package" | sha256sum -c - >/dev/null
    chmod 0700 "$package"
    "$package" --help >/dev/null
    mv -f "$package" "$dst"
    printf "%s  %s\n" "$expected" "$dst" >"$dir/installed.sha256"
    sha256sum -c "$dir/installed.sha256"
' <"$work/release"
