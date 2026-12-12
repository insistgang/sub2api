"""Regression tests for the small-host release path (no Docker daemon required)."""
import copy
import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import release as r


def ident(n):
    return 'sha256:' + str(n) * 64


def ref(n):
    return {'tag': 'sub2api-local:0.2.18-workbuddy.' + str(n), 'id': ident(n)}


class PolicyTests(unittest.TestCase):
    def test_fixed_layers_and_size(self):
        base = ['base', 'runtime']
        for change in ['one', 'two', 'three']:
            r.check_layers(base, [*base, change], 684_000_000)
        for layers, size in [(base, 600), (['unknown', 'runtime', 'x'], 500),
                             ([*base, 'old', 'new'], 1), ([*base, 'x'], 700_000_001)]:
            with self.assertRaises(r.Refusal):
                r.check_layers(base, layers, size)

    def test_rotation_and_previous_are_bounded(self):
        state = {'current': ref(2), 'previous': ref(1), 'retire': []}
        for n in range(3, 8):
            nxt = r.promote(state, ref(n))
            self.assertEqual(nxt['current'], ref(n))
            self.assertEqual(nxt['previous'], ref(n - 1))
            self.assertEqual(nxt['retire'], [ref(n - 2)])
            nxt['retire'].clear()
            state = nxt
        back = r.promote(state, state['previous'])
        self.assertEqual(back['current'], ref(6))
        self.assertEqual(back['previous'], ref(7))
        self.assertEqual(back['retire'], [])

    def test_only_known_unreferenced_exact_image_can_retire(self):
        victim = ref(1)
        state = {'runtime': ref(3), 'current': ref(5), 'previous': ref(4), 'retire': [victim]}
        self.assertTrue(r.disposable(state, victim, ident(1), set()))
        for item, actual, used in [
            (ref(2), ident(2), set()), (victim, ident(6), set()),
            (victim, ident(1), {ident(1)}), (victim, ident(1), {victim['tag']}),
            ({'id': ident(1), 'tag': 'postgres:15'}, ident(1), set())
        ]:
            self.assertFalse(r.disposable(state, item, actual, used))
        for key in ('runtime', 'current', 'previous'):
            protected = state[key]
            state['retire'].append(protected)
            self.assertFalse(r.disposable(state, protected, protected['id'], set()))

    def test_only_expected_compose_changes(self):
        cfg = {'services': {n: {'image': 'unchanged', 'environment': {'SAFE': 'yes'}}
                            for n in ('sub2api', 'db', 'redis')}}
        proposed = r.with_logs(cfg)
        r.validate_difference(cfg, proposed, logs=True)
        self.assertNotIn('logging', cfg['services']['db'])
        for entry in proposed['services'].values():
            self.assertEqual(entry['logging']['options'], {'max-size': '10m', 'max-file': '3'})
        proposed['services']['db']['image'] = 'unexpected'
        with self.assertRaises(r.Refusal):
            r.validate_difference(cfg, proposed, logs=True)
        updated = copy.deepcopy(cfg)
        updated['services']['sub2api']['image'] = ref(1)['tag']
        r.validate_difference(cfg, updated, image=ref(1)['tag'])
        updated['services']['redis']['environment']['SAFE'] = 'no'
        with self.assertRaises(r.Refusal):
            r.validate_difference(cfg, updated, image=ref(1)['tag'])

    def test_disk_thresholds(self):
        for n, level in [(69.9, 'ok'), (70, 'warning'), (84, 'warning'), (85, 'critical')]:
            self.assertEqual(r.disk_level(n), level)


    def test_logging_maintenance_blocks_image_volume_and_ownership_drift(self):
        cfg = {'services': {'db': {'image': 'pg:15', 'volumes': [
            {'type': 'volume', 'source': 'pgdata', 'target': '/data'}]}},
            'volumes': {'pgdata': {'name': 'actual-volume'}}}
        info = {'Image': ident(2), 'Config': {'Labels': {'com.docker.compose.project': 'sub2api',
                                                        'com.docker.compose.service': 'db'}},
                'Mounts': [{'Type': 'volume', 'Name': 'actual-volume', 'Destination': '/data', 'RW': True}]}
        r.check_mounts(cfg, 'db', info, ident(2))
        with self.assertRaises(r.Refusal):
            r.check_mounts(cfg, 'db', info, ident(3))
        for field, value in [('Name', 'other'), ('RW', False), ('Destination', '/other')]:
            moved = copy.deepcopy(info)
            moved['Mounts'][0][field] = value
            with self.assertRaises(r.Refusal):
                r.check_mounts(cfg, 'db', moved, ident(2))
        info['Config']['Labels']['com.docker.compose.project'] = 'different-project'
        with self.assertRaises(r.Refusal):
            r.check_mounts(cfg, 'db', info, ident(2))

    def test_log_rotation_does_not_override_unknown_options(self):
        cfg = {'services': {'db': {'logging': {'driver': 'syslog'}}}}
        with self.assertRaises(r.Refusal):
            r.with_logs(cfg)

    def test_backup_retention_preserves_unregistered_files_and_changed_dumps(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            records = []
            for i in range(5):
                f = path / (str(i) * 32 + '.dump')
                f.write_bytes(b'test')
                records.append({'name': f.name, 'sha256': hashlib.sha256(b'test').hexdigest()})
            (path / records[0]['name']).write_bytes(b'changed')
            (path / 'historic.dump').write_bytes(b'unmanaged')
            r.trim_backups(path, records, 2)
            self.assertEqual(sorted(p.name for p in path.iterdir()), sorted(
                ['historic.dump'] + [records[i]['name'] for i in (0, 3, 4)]))
            with self.assertRaises(r.Refusal):
                r.trim_backups(path, records, 0)

    def test_rejects_unsafe_archive_entries_and_duplicate_manifest(self):
        for name in ('../sub2api', '/app/sub2api', 'other', 'build.json'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                archive = io.BytesIO()
                with tarfile.open(fileobj=archive, mode='w:gz') as tar:
                    for member in ['build.json', name]:
                        info = tarfile.TarInfo(member)
                        info.size = 2
                        tar.addfile(info, io.BytesIO(b'{}'))
                archive.seek(0)
                with self.assertRaises(r.Refusal):
                    r.unpack(archive, Path(tmp))

    def test_release_branch_not_inherited(self):
        self.assertEqual(r.release_tag('0.2.18-workbuddy.25'), 'sub2api-local:0.2.18-workbuddy.25')
        for bad in ['latest', '0.2.18-workbuddy.25;rm', 'prod:1', '/tmp/file', 'verify-1234']:
            with self.assertRaises(r.Refusal):
                r.release_tag(bad)


class TransactionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for key, name in [('ROOT', '.'), ('BASE', 'docker-compose.yml'), ('STATE', 'state.json'), ('PENDING', 'pending.json'),
                          ('OVERRIDE', 'docker-compose.override.yml')]:
            patched = patch.object(r, key, self.root / name)
            patched.start()
            self.addCleanup(patched.stop)
        self.state = {'current': ref(2), 'previous': ref(1), 'retire': []}
        self.before = b'{"services":{"sub2api":{"image":"old"}}}\n'
        self.after = b'{"services":{"sub2api":{"image":"new"}}}\n'
        r.save(r.BASE, b'services: {}')
        r.save(r.STATE, self.state)
        check = patch.object(r, 'confirm_tag')
        check.start()
        self.addCleanup(check.stop)
        self.enterContext(patch.object(r, "tags", return_value={}))
        r.save(r.OVERRIDE, self.before)

    def test_healthy_promotion_commits_before_any_retirement(self):
        with patch.object(r, 'restart_and_check') as restart:
            def check(*args):
                self.assertTrue(r.PENDING.exists())
                self.assertEqual(json.loads(r.STATE.read_text()), self.state)
                self.assertEqual(r.OVERRIDE.read_bytes(), self.after)
            restart.side_effect = check
            r.transaction(self.state, ref(4), self.before, self.after, logs=False)
        self.assertFalse(r.PENDING.exists())
        self.assertEqual(json.loads(r.STATE.read_text()), r.promote(self.state, ref(4)))

    def test_failed_checks_restore_previous_config_and_inventory(self):
        with patch.object(r, 'restart_and_check', side_effect=[r.Refusal('health'), None]) as restart:
            with self.assertRaisesRegex(r.Refusal, 'health'):
                r.transaction(self.state, ref(4), self.before, self.after, logs=False)
            self.assertEqual(restart.call_count, 2)
            self.assertEqual(restart.call_args.args[0], self.state['current'])
        self.assertEqual(r.OVERRIDE.read_bytes(), self.before)
        self.assertEqual(json.loads(r.STATE.read_text()), self.state)
        self.assertFalse(r.PENDING.exists())

    def test_failed_restore_leaves_journal_and_rejects_overwriting_manual_edit(self):
        with patch.object(r, 'restart_and_check', side_effect=r.Refusal('failed')):
            with self.assertRaises(r.Refusal):
                r.transaction(self.state, ref(4), self.before, self.after, logs=False)
        self.assertTrue(r.PENDING.exists())
        r.OVERRIDE.write_bytes(b'externally edited')
        with self.assertRaises(r.Refusal):
            r.recover()
        self.assertEqual(r.OVERRIDE.read_bytes(), b'externally edited')

    def test_logs_do_not_rotate_the_app_history(self):
        with patch.object(r, 'restart_and_check'):
            r.transaction(self.state, self.state['current'], self.before, self.after, logs=True)
        self.assertEqual(json.loads(r.STATE.read_text()), self.state)

    def test_no_change_when_configuration_moved(self):
        with patch.object(r, 'restart_and_check') as restart:
            with self.assertRaises(r.Refusal):
                r.transaction(self.state, ref(4), b'stale', self.after, logs=False)
            restart.assert_not_called()
        self.assertFalse(r.PENDING.exists())




    def test_delayed_recovery_remembers_failed_release_without_touching_rollback(self):
        with patch.object(r, 'restart_and_check', side_effect=r.Refusal('unavailable')):
            with self.assertRaises(r.Refusal):
                r.transaction(self.state, ref(4), self.before, self.after, logs=False)
        with patch.object(r, 'restart_and_check'), patch.object(r, 'discard') as discard:
            r.recover()
            discard.assert_called_once_with(ref(4))
        self.assertEqual(json.loads(r.STATE.read_text())['previous'], ref(1))

    def test_reverting_a_rollback_never_discards_previous(self):
        with patch.object(r, 'restart_and_check', side_effect=[r.Refusal('down'), None]), \
                patch.object(r, 'discard') as discard:
            with self.assertRaises(r.Refusal):
                r.transaction(self.state, ref(1), self.before, self.after, logs=False)
            discard.assert_not_called()

    def test_busy_release_cannot_start_a_dump(self):
        with patch.object(r, 'check_idle', side_effect=r.Refusal('busy')), patch.object(r, 'backup') as backup:
            with self.assertRaisesRegex(r.Refusal, 'busy'):
                r.pre_switch(self.state)
            backup.assert_not_called()

    def test_unhealthy_application_allows_only_owned_rollback(self):
        cfg = {'services': {'sub2api': {'image': ref(2)['tag']}}}
        unhealthy = {'Image': ref(2)['id'], 'State': {'Running': False, 'Status': 'exited'},
                     'Config': {'Labels': {'com.docker.compose.project': 'sub2api',
                                           'com.docker.compose.service': 'sub2api'}}}
        with patch.object(r, 'container', return_value=unhealthy), patch.object(r, 'config', return_value=cfg):
            r.confirm_owner(ref(2))
            with self.assertRaises(r.Refusal):
                r.confirm_live(ref(2))
            with self.assertRaises(r.Refusal):
                r.confirm_owner(ref(4))

    def test_timeout_removes_only_owned_probe(self):
        from subprocess import TimeoutExpired
        def fake(*args, **kwargs):
            if args[0] == 'create':
                return 'a' * 64
            if args[0] == 'start':
                raise TimeoutExpired('probe', 2)
            return ''
        with patch.object(r, 'docker', side_effect=fake) as cli:
            with self.assertRaises(TimeoutExpired):
                r.verify_program(ident(2), {})
            self.assertEqual(cli.call_args.args, ('rm', '-f', 'a' * 64))


class ImageSafetyTests(unittest.TestCase):
    def test_rehearsal_only_removes_its_own_exact_tag(self):
        item = {'tag': 'sub2api-local:verify-abc', 'id': ident(5)}
        with patch.object(r, 'tags', return_value={item['tag']: ident(6)}), patch.object(r, 'docker') as cli:
            r.discard(item)
            cli.assert_not_called()
        with patch.object(r, 'tags', return_value={item['tag']: ident(5)}), patch.object(r, 'docker') as cli:
            r.discard(item)
            cli.assert_called_once_with('image', 'rm', '--no-prune', item['tag'])

    def test_live_release_is_not_discarded_if_retirement_failed(self):
        with tempfile.TemporaryDirectory() as root, patch.object(r, 'docker') as cli:
            current = ref(5)
            with patch.object(r, 'STATE', Path(root) / 'state'), patch.object(r, 'PENDING', Path(root) / 'journal'), \
                    patch.object(r, 'tags', return_value={current['tag']: current['id']}):
                r.save(r.STATE, {'current': current, 'previous': ref(3)})
                r.discard(current)
                cli.assert_not_called()

    def test_expected_tag_cannot_be_previous_release_or_runtime(self):
        for item in (ref(3), ref(4)):
            state = {'runtime': ref(1), 'current': ref(3), 'previous': ref(4)}
            with patch.object(r, 'tags', return_value={}):
                with self.assertRaises(r.Refusal):
                    r.check_target(state, item['tag'])

    def test_reject_candidate_with_runtime_env_drift(self):
        runtime = {'Config': {'Env': ['A=1']}, 'RootFS': {'Layers': ['a']}}
        test = {'Config': {'Env': ['A=2']}, 'RootFS': {'Layers': ['a', 'x']}, 'Size': 65}
        with self.assertRaises(r.Refusal):
            r.verify_runtime(runtime, test)
        test['Config']['Env'] = ['A=1']
        test['Config']['Labels'] = {'only': 'metadata'}
        r.verify_runtime(runtime, test)


if __name__ == '__main__':
    unittest.main()
