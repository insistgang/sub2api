#!/usr/bin/env python3
"""Pinned, one-layer releases for the small WorkBuddy Compose deployment."""
import argparse
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import uuid

ROOT = Path('/opt/sub2api-release')
APP = Path('/opt/sub2api')
BASE = APP / 'docker-compose.yml'
OVERRIDE = APP / 'docker-compose.override.yml'
STATE = ROOT / 'state.json'
PENDING = ROOT / 'pending.json'
PRICES = '/app/resources/model-pricing/model_prices_and_context_window.json'
LOGGING = {'driver': 'json-file', 'options': {'max-size': '10m', 'max-file': '3'}}
SERVICES = ('sub2api', 'db', 'redis')
VERSION = r'\d+\.\d+\.\d+-workbuddy\.\d+'
REPO = 'sub2api-local:'
LIMIT = 700_000_000


class Refusal(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise Refusal(message)


def sha(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def save(path, value):
    """Write a private JSON document durably, including the rename."""
    require(not path.is_symlink(), 'Refusing symlink: ' + path.name)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(value if isinstance(value, bytes) else (json.dumps(value, indent=2) + '\n').encode())
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def run(*args, timeout=45, stdin=None, stdout=subprocess.PIPE):
    # Never emit resolved Compose config, credentials, raw logs or process stderr.
    p = subprocess.run(args, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE, timeout=timeout)
    require(p.returncode == 0, f'{args[0]} {args[1]} exited {p.returncode}')
    return p.stdout.decode().strip() if p.stdout is not None else ''


def docker(*args, **kw):
    return run('docker', *args, **kw)


def compose(*args, override=OVERRIDE, base_only=False):
    files = ['-f', str(BASE)]
    if not base_only:
        files += ['-f', str(override)]
    return docker('compose', '--project-directory', str(APP), '-p', 'sub2api',
                  *files, *args, timeout=150)


def config(**kw):
    return json.loads(compose('config', '--format', 'json', **kw))


def image(name):
    return json.loads(docker('image', 'inspect', name))[0]


def container(name='sub2api'):
    return json.loads(docker('container', 'inspect', name))[0]


def tags():
    lines = docker('image', 'ls', '--no-trunc', '--format', '{{.Repository}}:{{.Tag}}|{{.ID}}')
    return dict(s.split('|', 1) for s in lines.splitlines())


def release_tag(version):
    require(re.fullmatch(VERSION, version), 'Expected X.Y.Z-workbuddy.N')
    return REPO + version


def release_ref(name):
    require(name.startswith(REPO) and release_tag(name[len(REPO):]) == name, 'Unexpected image name')
    return {'tag': name, 'id': image(name)['Id']}


def check_layers(runtime, layers, size):
    require(runtime and layers[:-1] == runtime, 'Expected exactly one layer above pinned runtime')
    require(0 < size <= LIMIT, 'Image outside 700 MB budget')


def disk_level(percent):
    return 'critical' if percent >= 85 else 'warning' if percent >= 70 else 'ok'


def disk():
    fs = os.statvfs(ROOT)
    available = fs.f_bavail * fs.f_frsize
    used = (fs.f_blocks - fs.f_bfree) * fs.f_frsize
    percent = 100 * used / (used + available)
    return {'available_GiB': round(available / 2**30, 2), 'used_percent': round(percent, 1),
            'level': disk_level(percent)}


def with_logs(cfg):
    out = copy.deepcopy(cfg)
    for name in SERVICES:
        service = out['services'].setdefault(name, {})
        existing = service.get('logging')
        require(existing in (None, LOGGING, {'driver': 'json-file'}),
                f'Preserve custom logging on {name} and review manually')
        service['logging'] = copy.deepcopy(LOGGING)
    return out


def validate_difference(old, new, *, image=None, logs=False):
    expected = with_logs(old) if logs else copy.deepcopy(old)
    if image:
        expected['services']['sub2api']['image'] = image
    require(expected == new, 'Unexpected changes in resolved Compose configuration')


def promote(state, target):
    result = copy.deepcopy(state)
    result['current'], result['previous'] = target, state['current']
    if state['previous'] != target:
        result['retire'].append(state['previous'])
    return result


def disposable(state, item, actual, used):
    names = {item['id'], item['tag']}
    protected = {state[k][f] for k in ('runtime', 'current', 'previous') for f in ('id', 'tag')}
    return bool(item in state['retire'] and actual == item['id']
                and re.fullmatch(re.escape(REPO) + VERSION, item['tag'])
                and names.isdisjoint(used | protected))


def trim_backups(directory, records, keep):
    require(keep >= 1, 'Keep at least one database snapshot')
    remaining = []
    for record in records[:-keep]:
        name = record['name']
        require(re.fullmatch(r'[0-9a-f]{32}\.dump', name), 'Invalid backup record')
        path = directory / name
        if path.is_symlink() or (path.exists() and sha(path) != record['sha256']):
            remaining.append(record)
        elif path.is_file():
            path.unlink()
    return remaining + records[-keep:]


def unpack(stream, directory):
    limits = {'build.json': 65536, 'sub2api': 250_000_000, 'pricing-fallback.json': 10_000_000}
    with tarfile.open(fileobj=stream, mode='r|gz') as archive:
        for entry in archive:
            require(entry.name in limits and entry.isfile() and 0 < entry.size <= limits.pop(entry.name),
                    'Unexpected or duplicate release archive member')
            with (directory / entry.name).open('xb') as f:
                shutil.copyfileobj(archive.extractfile(entry), f)
    require(not limits, 'Incomplete release archive')
    meta = json.loads((directory / 'build.json').read_bytes())
    release_tag(meta['version'])
    require(re.fullmatch('[0-9a-f]{40}', meta['commit']), 'Release must identify a Git commit')
    return meta


def confirm_tag(ref):
    require(image(ref['tag'])['Id'] == ref['id'], 'Image tag moved: ' + ref['tag'])


def confirm_owner(ref):
    current = container()
    labels = current['Config']['Labels']
    require(labels.get('com.docker.compose.project') == 'sub2api' and
            labels.get('com.docker.compose.service') == 'sub2api', 'Unexpected Compose ownership')
    require(current['Image'] == ref['id'], 'Unexpected application image')
    require(config()['services']['sub2api']['image'] == ref['tag'], 'Compose and application disagree')
    return current


def confirm_live(ref):
    current = confirm_owner(ref)
    require(current['State']['Running'] and current['State'].get('Health', {}).get('Status') == 'healthy',
            'Application unhealthy')
    with urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4) as response:
        require(response.status == 200 and json.load(response).get('status') == 'ok', 'Health endpoint failed')
    program = current['Config']['Labels'].get('local.sub2api.binary-sha256')
    require(program and sha(Path('/proc') / str(current['State']['Pid']) / 'exe') == program,
            'Live binary is different from the release')
    require(docker('exec', 'sub2api-db', 'sh', '-c',
                   'psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atqc "SELECT 1"') == '1',
            'PostgreSQL check failed')


def check_mounts(cfg, service, info, expected_id):
    labels = info['Config']['Labels']
    require(labels.get('com.docker.compose.project') == 'sub2api' and
            labels.get('com.docker.compose.service') == service and info['Image'] == expected_id,
            f'Unexpected project or image for {service}')
    expected = set()
    for entry in cfg['services'][service]['volumes']:
        kind, src = entry['type'], entry['source']
        require(kind in ('volume', 'bind') and src, 'Only named volumes and bind mounts are supported')
        if kind == 'volume':
            src = cfg['volumes'][src]['name']
        expected.add((kind, src, entry['target'], not entry.get('read_only', False)))
    actual = {(m['Type'], m['Name'] if m['Type'] == 'volume' else m['Source'], m['Destination'], m['RW'])
              for m in info['Mounts']}
    require(expected and expected == actual, f'Unexpected persistent mounts for {service}')


def check_stack(cfg):
    for service in SERVICES:
        spec = cfg['services'][service]
        check_mounts(cfg, service, container(spec['container_name']), image(spec['image'])['Id'])


def logging_active():
    for name in ('sub2api', 'sub2api-db', 'sub2api-redis'):
        actual = container(name)['HostConfig']['LogConfig']
        if actual['Type'] != LOGGING['driver'] or not LOGGING['options'].items() <= actual['Config'].items():
            return False
    return True


def up_args(logs):
    args = ['up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '90']
    return args + (list(SERVICES) if logs else ['--no-deps', 'sub2api'])


def restart_and_check(target, logs):
    confirm_tag(target)
    compose(*up_args(logs))
    confirm_live(target)
    if logs:
        cfg = config()
        check_stack(cfg)
        if cfg['services']['sub2api'].get('logging') == LOGGING:
            require(logging_active(), 'Log rotation did not take effect')


def recover():
    journal = json.loads(PENDING.read_bytes())
    before, after = (journal[k].encode() for k in ('before', 'after'))
    previous = journal['state']
    require(OVERRIDE.read_bytes() in (before, after), 'External override change, recovery refused')
    require(sha(BASE) == journal['base'], 'Base Compose changed during release')
    require(json.loads(STATE.read_bytes()) in (previous, journal['next']), 'Inventory changed during release')
    confirm_tag(previous['current'])
    save(OVERRIDE, before)
    restart_and_check(previous['current'], journal['logs'])
    save(STATE, previous)
    PENDING.unlink()
    failed = journal['next']['current']
    if failed not in (previous['previous'], previous['current']):
        discard(failed)


def transaction(state, target, before, after, *, logs):
    require(not PENDING.exists() and OVERRIDE.read_bytes() == before, 'Deployment changed while preparing')
    require(json.loads(STATE.read_bytes()) == state, 'Stale release inventory')
    nxt = state if logs else promote(state, target)
    save(PENDING, {'before': before.decode(), 'after': after.decode(), 'state': state,
                   'next': nxt, 'logs': logs, 'base': sha(BASE)})
    try:
        save(OVERRIDE, after)
        restart_and_check(target, logs)
        require(OVERRIDE.read_bytes() == after, 'Concurrent configuration edit')
        save(STATE, nxt)
        PENDING.unlink()
    except BaseException:
        recover()
        raise


def check_idle(state):
    probe = Path(state['probe'])
    require(sha(probe) == state['probe_sha256'], 'Drain probe changed')
    for i in range(3):
        if i:
            time.sleep(1)
        result = json.loads(run(sys.executable, '-B', str(probe), timeout=15))
        require(result.get('observed_quiet') is True and result['counts'] and
                not any(result['counts'].values()), 'Requests in progress, retry when idle')


def backup(state):
    # The dump is produced by the Docker client writing directly into a bounded file.
    available = shutil.disk_usage(ROOT).free
    require(available > 2 * 2**30, 'Insufficient free space for a backup')
    directory = ROOT / 'backups'
    directory.mkdir(mode=0o700, exist_ok=True)
    name = uuid.uuid4().hex + '.dump'
    path = directory / name
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        pending = Path(tmp) / name
        with pending.open('xb') as out:
            soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
            limit = available - 2**30
            if soft != resource.RLIM_INFINITY:
                limit = min(soft, limit)
            try:
                resource.setrlimit(resource.RLIMIT_FSIZE, (limit, hard))
                docker('exec', 'sub2api-db', 'sh', '-c',
                       'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc --no-owner --lock-wait-timeout=5000',
                       stdout=out, timeout=300)
            finally:
                resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
        with pending.open('rb') as src:
            docker('exec', '-i', 'sub2api-db', 'pg_restore', '--file=/dev/null',
                   stdin=src, timeout=300)
        pending.rename(path)
    state['backups'].append({'name': name, 'sha256': sha(path)})
    save(STATE, state)
    state['backups'] = trim_backups(directory, state['backups'], state['keep_backups'])
    save(STATE, state)


def pre_switch(state):
    check_idle(state)
    backup(state)
    check_idle(state)


def retire(state):
    """Only release tags explicitly recorded by our own successful promotions."""
    confirm_live(state['current'])
    for pending in list(state['retire']):
        refs = tags()
        if pending['tag'] in refs:
            used = set()
            for k in ('runtime', 'current', 'previous'):
                confirm_tag(state[k])
            for source in (config(), config(base_only=True)):
                used.update(s.get('image') for s in source['services'].values())
            ids = docker('ps', '-aq').split()
            require(ids, 'Cannot inspect containers')
            info = docker('container', 'inspect', '--format', '{{.Image}}|{{.Config.Image}}', *ids)
            for line in info.splitlines():
                used.update(line.split('|'))
            if not disposable(state, pending, refs[pending['tag']], used):
                print('Protected changed or referenced image:', pending['tag'])
                continue
            confirm_tag(pending)
            docker('image', 'rm', '--no-prune', pending['tag'])
        state['retire'].remove(pending)
        save(STATE, state)
    state['backups'] = trim_backups(ROOT / 'backups', state['backups'], state['keep_backups'])
    save(STATE, state)


def plan(state, target, *, logs=False, apply=False):
    """Resolve and compare configuration before allowing any change to production."""
    confirm_tag(target)
    if target == state['previous']:
        confirm_owner(state['current'])
    else:
        confirm_live(state['current'])
    before = OVERRIDE.read_bytes()
    base_digest = sha(BASE)
    override = json.loads(before)
    if logs:
        override = with_logs(override)
        nxt = ROOT / 'logging.next.json'
    else:
        override['services']['sub2api']['image'] = target['tag']
        nxt = ROOT / 'candidate.json'
    after = (json.dumps(override, indent=2) + '\n').encode()
    save(nxt, after)
    original = config()
    if logs:
        check_stack(original)
    proposed = config(override=nxt)
    validate_difference(original, proposed, logs=logs, image=None if logs else target['tag'])
    compose('--dry-run', *up_args(logs), override=nxt)
    if not apply:
        if not logs:
            nxt.unlink()
        print('Compose preview OK:', 'logging for app/db/redis' if logs else target['tag'])
        return
    if logs and logging_active() and proposed == original:
        print('Log limits already active')
        return
    pre_switch(state)
    require(sha(BASE) == base_digest and original == config(), 'Compose drift')
    confirm_tag(target)
    if logs:
        check_stack(original)
    transaction(state, target, before, after, logs=logs)
    nxt.unlink(missing_ok=True)
    print('Healthy:', target['tag'])
    retire(json.loads(STATE.read_bytes()))


def check_target(state, name):
    require(name not in tags() and all(state[k]['tag'] != name for k in ('runtime', 'current', 'previous')),
            'Use a fresh release version, existing tags are never overwritten')


def verify_runtime(base, candidate):
    check_layers(base['RootFS']['Layers'], candidate['RootFS']['Layers'], candidate['Size'])
    def config_without_labels(info):
        return {k: v for k, v in info['Config'].items() if k != 'Labels'}
    require(config_without_labels(candidate) == config_without_labels(base), 'Runtime settings changed')


def discard(item):
    """Delete only our transient tag. Never force-remove an image or prune parents."""
    if PENDING.exists() or tags().get(item['tag']) != item['id']:
        return
    if STATE.is_file():
        state = json.loads(STATE.read_bytes())
        if item in (state['current'], state['previous'], state.get('runtime')):
            return
    docker('image', 'rm', '--no-prune', item['tag'])


def copy_live(directory, state):
    current = state['current']
    labels = image(current['id'])['Config']['Labels']
    docker('cp', 'sub2api:/app/sub2api', str(directory / 'sub2api'))
    docker('cp', 'sub2api:' + PRICES, str(directory / 'pricing-fallback.json'))
    require(sha(directory / 'sub2api') == labels['local.sub2api.binary-sha256'], 'Unexpected running binary')
    return {'version': labels['org.opencontainers.image.version'],
            'commit': labels['org.opencontainers.image.revision'],
            'built_utc': labels['org.opencontainers.image.created'],
            'binary_sha256': sha(directory / 'sub2api'),
            'pricing_fallback_sha256': sha(directory / 'pricing-fallback.json')}


def verify_program(candidate, metadata):
    def isolated(command, *args):
        cid = docker('create', '--pull', 'never', '--network', 'none', '--read-only',
                     '--cap-drop', 'ALL', '--entrypoint', command, candidate, *args)
        require(re.fullmatch('[0-9a-f]{64}', cid), 'Missing probe container ID')
        try:
            output = docker('start', '--attach', cid, timeout=20)
            require(container(cid)['State']['ExitCode'] == 0, 'Isolated image check failed')
            return output
        finally:
            docker('rm', '-f', cid)
    sums = isolated('sha256sum', '/app/sub2api', PRICES)
    require([line.split()[0] for line in sums.splitlines()] ==
            [metadata['binary_sha256'], metadata['pricing_fallback_sha256']], 'Payload integrity check failed')
    version = isolated('/bin/sh', '-c', '/app/sub2api -version 2>&1')
    expected = 'Sub2API {version} (commit: {commit}, built: {built_utc})'.format(**metadata)
    require(expected in version, 'Incorrect binary build metadata')


def package(state, *, current=False, apply=False):
    from release_oci import write_image
    require(not (apply and current), 'Rehearsal cannot be applied')
    require(shutil.disk_usage(ROOT).free > 2 * 2**30, 'Require 2 GiB free for staging and rollback')
    runtime = state['runtime']
    confirm_tag(runtime)
    with tempfile.TemporaryDirectory(dir=ROOT, prefix='stage-') as path:
        directory = Path(path)
        meta = copy_live(directory, state) if current else unpack(sys.stdin.buffer, directory)
        name = release_tag(meta['version']) if apply else REPO + 'verify-' + uuid.uuid4().hex
        check_target(state, name)
        base_tar = directory / 'base.tar'
        archive = directory / 'candidate.tar'
        docker('image', 'save', '-o', str(base_tar), runtime['tag'], timeout=180)
        digest = write_image(base_tar, archive, runtime_id=runtime['id'], target_tag=name,
                             binary=directory / 'sub2api', pricing=directory / 'pricing-fallback.json',
                             metadata={**meta, 'target_tag': name})
        target = {'tag': name, 'id': digest}
        check_target(state, name)
        try:
            docker('image', 'load', '-i', str(archive), timeout=180)
            confirm_tag(target)
            candidate = image(name)
            verify_runtime(image(runtime['id']), candidate)
            verify_program(digest, meta)
            print(json.dumps({'verified': meta['version'], 'commit': meta['commit'],
                              'image_bytes': candidate['Size'], 'layers': len(candidate['RootFS']['Layers']),
                              'manifest': digest}))
            plan(state, target, apply=apply)
        finally:
            discard(target)
            (ROOT / 'candidate.json').unlink(missing_ok=True)


def initialize(args):
    require(not STATE.exists() and not PENDING.exists(), 'Already initialized')
    require(args.runtime and args.runtime_id and args.previous and args.probe, 'Missing initial references')
    require(1 <= args.keep_backups <= 365, 'Invalid backup retention')
    runtime = release_ref(args.runtime)
    require(runtime['id'] == args.runtime_id, 'Supply the approved runtime manifest digest')
    base = image(runtime['id'])
    require(base['Os'] == 'linux' and base['Architecture'] == 'amd64', 'Expected linux/amd64')
    current = release_ref(config()['services']['sub2api']['image'])
    previous = release_ref(args.previous)
    require(len({current['id'], previous['id'], runtime['id']}) == 3, 'References must differ')
    probe = Path(args.probe).resolve(strict=True)
    require(probe.is_file() and probe.stat().st_uid == 0 and not probe.stat().st_mode & 0o022,
            'Use a trusted root-owned drain probe')
    confirm_live(current)
    for target in (current, previous):
        ref = image(target['id'])
        layers = ref['RootFS']['Layers']
        prefix = base['RootFS']['Layers']
        require(layers[:len(prefix)] == prefix and len(prefix) < len(layers) <= len(prefix) + 3
                and ref['Size'] <= LIMIT, 'Bootstrap requires compact versions sharing the pinned runtime')
        require(ref['Config']['Labels'].get('org.opencontainers.image.version') == target['tag'][len(REPO):],
                'Release tag and image metadata disagree')
    save(STATE, {'runtime': runtime, 'current': current, 'previous': previous, 'retire': [],
                 'probe': str(probe), 'probe_sha256': sha(probe),
                 'keep_backups': args.keep_backups, 'backups': []})


def status(state):
    app = container()
    live = image(app['Image'])
    print(json.dumps({'current': state['current']['tag'], 'previous': state['previous']['tag'],
                      'live_matches': app['Image'] == state['current']['id'],
                      'health': app['State'].get('Health', {}).get('Status', app['State']['Status']),
                      'runtime': state['runtime'], 'disk': disk(), 'logging_active': logging_active(),
                      'image_bytes': live['Size'], 'layers': len(live['RootFS']['Layers']),
                      'pending_recovery': PENDING.exists(), 'pending_retirements': len(state['retire']),
                      'managed_backups': len(state['backups'])}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init')
    for name in ('runtime', 'runtime-id', 'previous', 'probe'):
        init.add_argument('--' + name, required=True)
    init.add_argument('--keep-backups', type=int, default=7)
    for name in ('status', 'rehearse', 'verify'):
        commands.add_parser(name)
    for name in ('deploy', 'rollback', 'logs', 'recover', 'cleanup'):
        commands.add_parser(name).add_argument('--apply', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    require(os.geteuid() == 0 and ROOT.resolve() == ROOT and ROOT.stat().st_uid == 0
            and not ROOT.stat().st_mode & 0o077, 'Use the private root-owned install directory')
    require(OVERRIDE.is_file() and not OVERRIDE.is_symlink() and BASE.is_file(), 'Check Compose files')
    with (ROOT / 'release.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.command == 'init':
            initialize(args)
        if args.command == 'recover':
            require(args.apply and PENDING.is_file(), 'Use recover --apply only for a pending transaction')
            recover()
        state = json.loads(STATE.read_bytes())
        if args.command == 'status':
            status(state)
            return
        require(not PENDING.exists(), 'Interrupted release, check status and recover first')
        for key in ('runtime', 'current', 'previous'):
            confirm_tag(state[key])
        if args.command != 'rollback':
            confirm_live(state['current'])
        if args.command in ('rehearse', 'verify', 'deploy'):
            package(state, current=args.command == 'rehearse', apply=getattr(args, 'apply', False))
        elif args.command == 'logs':
            plan(state, state['current'], logs=True, apply=args.apply)
        elif args.command == 'rollback':
            plan(state, state['previous'], apply=args.apply)
        elif args.command == 'cleanup':
            if args.apply:
                retire(state)
            else:
                print('Registered retirement candidates:', [v['tag'] for v in state['retire']])
        status(json.loads(STATE.read_bytes()))


if __name__ == '__main__':
    try:
        main()
    except (Refusal, OSError, ValueError, KeyError, tarfile.TarError, subprocess.TimeoutExpired) as exc:
        # Never dump raw command arguments or environment on a production host.
        sys.exit(str(exc) if isinstance(exc, Refusal) else 'Release failed: ' + type(exc).__name__)
