#!/bin/sh
set -eu

repo_root=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
cd "$repo_root"

python3 - <<'PY'
from pathlib import Path

dockerfiles = {
    'deploy/Dockerfile.prebuilt': 'sub2api-linux-amd64 /app/sub2api',
    'deploy/Dockerfile': '/app/sub2api /app/sub2api',
    'Dockerfile.goreleaser': 'sub2api /app/sub2api',
}

for filename, copy_detail in dockerfiles.items():
    source = Path(filename).read_text()
    copies = [line for line in source.splitlines() if line.startswith('COPY ') and copy_detail in line]
    assert len(copies) == 1, f'{filename}: expected one binary COPY, found {copies!r}'
    copy = copies[0]
    assert '--chmod=0755' in copy, f'{filename}: executable mode must be set in COPY: {copy}'
    assert '--chown=' in copy, f'{filename}: binary ownership must be set in COPY: {copy}'
    assert 'chmod ' not in source.replace(copy, ''), f'{filename}: found a later chmod instruction'
    assert 'chown -R sub2api:sub2api /app' not in source, f'{filename}: recursive /app ownership rewrite remains'

for filename in ('deploy/Dockerfile', 'Dockerfile.goreleaser'):
    source = Path(filename).read_text()
    assert 'RUN mkdir -p /app/data && chown sub2api:sub2api /app /app/data' in source, \
        f'{filename}: /app/data must remain writable by sub2api'
    assert 'COPY --chmod=0755 deploy/docker-entrypoint.sh /app/docker-entrypoint.sh' in source, \
        f'{filename}: entrypoint executable mode must be set at copy time'

print('docker COPY ownership and executable-mode checks passed')
PY
