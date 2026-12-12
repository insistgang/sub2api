#!/usr/bin/env bash
# Build a reviewed commit in an isolated directory. No working-tree files enter the bundle.
set -euo pipefail
umask 077
if [[ $# != 3 || ! $1 =~ ^[0-9]+\.[0-9]+\.[0-9]+-workbuddy\.[0-9]+$ ]]; then
    echo "Usage: $0 X.Y.Z-workbuddy.N GIT_REF NEW_BUNDLE.tar.gz" >&2
    exit 2
fi
version=$1
repo=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
commit=$(git -C "$repo" rev-parse --verify --end-of-options "$2^{commit}")
built=$(date -u +%Y-%m-%dT%H:%M:%SZ)
temp=$(mktemp -d "${TMPDIR:-/tmp}/sub2api-build.XXXXXXXX")
trap 'rm -rf "$temp"' EXIT
echo "Building $version from $commit" >&2
git -C "$repo" archive "$commit" | tar -x -C "$temp"
(
    cd "$temp/frontend"
    pnpm install --frozen-lockfile --prefer-offline
    pnpm run build
    cd "$temp/backend"
    test -s internal/web/dist/index.html
    CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -mod=readonly -trimpath -tags embed \
        -ldflags="-s -w -X main.Version=$version -X main.Commit=$commit -X main.Date=$built -X main.BuildType=release" \
        -o "$temp/sub2api" ./cmd/server
    cp resources/model-pricing/model_prices_and_context_window.json "$temp/pricing-fallback.json"
)
python3 - "$temp" "$version" "$commit" "$built" "$3" <<'PY'
import hashlib
import json
from pathlib import Path
import sys
import tarfile

root = Path(sys.argv[1])
def checksum(name):
    h = hashlib.sha256()
    with (root / name).open('rb') as src:
        for chunk in iter(lambda: src.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()

metadata = dict(version=sys.argv[2], commit=sys.argv[3], built_utc=sys.argv[4],
                binary_sha256=checksum('sub2api'), pricing_fallback_sha256=checksum('pricing-fallback.json'))
(root / 'build.json').write_text(json.dumps(metadata) + '\n')
with tarfile.open(sys.argv[5], 'x:gz', compresslevel=3) as archive:
    for name in ('build.json', 'sub2api', 'pricing-fallback.json'):
        archive.add(root / name, arcname=name, recursive=False)
print(json.dumps(metadata))
PY
