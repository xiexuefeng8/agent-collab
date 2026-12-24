"""Offline write recovery with a reaped owner and disposable project."""
import json
import os
import subprocess
import sys
import time
from unittest.mock import patch

from test_reliability import LocalCase, cast
from ac_runs import Redactor, RunStore


class InterruptedWriteTests(LocalCase):
    def setUp(self):
        super().setUp()
        self.add_fake('one')
        self.store = RunStore(self.config_path, cast.write_json_atomic)
        self.rid = 'a' * 32
        self.path = self.store.directory(self.rid)
        self.path.mkdir(parents=True)
        self.record = self.path / 'record.json'
        self.lease = self.path / 'lease.json'
        owner = subprocess.Popen([sys.executable, '-B', '-c', 'pass'])
        owner.wait(timeout=10)
        self.info = dict(schema_version=1, id=self.rid, owner_pid=owner.pid,
                         folder=str(self.folder.resolve()), write=True, scene='work',
                         status='running', started_at=time.time()-90, ended_at=None,
                         identity={'member': 'one'})
        self.heartbeat = {'at': time.time()-60, 'progress': {}}
        self.save()

    def markers(self):
        return list(self.path.glob('write-release*.json'))

    def save(self):
        self.record.write_text(json.dumps(self.info), encoding='utf-8')
        self.lease.write_text(json.dumps(self.heartbeat), encoding='utf-8')

    def release(self):
        return self.store.release_interrupted(self.rid, self.folder)

    def test_confirmed_cli_release_preserves_evidence_and_only_unblocks_next_explicit_work(self):
        original = self.record.read_bytes(), self.lease.read_bytes()
        work = ('run', 'work', str(self.folder), 'task', '--to', 'one', '--json')
        release = ('release-write', self.rid, str(self.folder))
        self.assertNotEqual(self.cli(*work, '--force').returncode, 0)
        self.assertNotEqual(self.cli(*release).returncode, 0)
        self.assertFalse(self.markers())
        p = self.cli(*release, '--confirm-stopped')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(json.loads(p.stdout)['write_released'])
        self.assertEqual(self.store.read(self.rid)['status'], 'interrupted')
        self.assertEqual(list(self.store.root.iterdir()), [self.path])
        self.assertEqual(self.store.prune(0, 0), [])
        self.assertEqual(original, (self.record.read_bytes(), self.lease.read_bytes()))
        result = self.cli(*work)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'succeeded')

    def test_requires_dead_owner_and_backend_and_stale_heartbeat(self):
        for pid in (os.getpid(), None, False, 0, -1, 2**40):
            for source, field in ((self.info, 'owner_pid'), (self.heartbeat['progress'], 'backend_pid')):
                with self.subTest(pid=pid, field=field), patch.dict(source, {field: pid}):
                    self.save()
                    with self.assertRaises(ValueError):
                        self.release()
        for stamp in (time.time(), float('nan'), None, 0):
            with self.subTest(stamp=stamp):
                self.heartbeat['at'] = stamp
                self.save()
                with self.assertRaises(ValueError):
                    self.release()
        self.lease.write_text('{', encoding='utf-8')
        with self.assertRaises(ValueError):
            self.release()
        self.assertFalse(self.markers())

    def test_rejects_unrelated_or_replaced_folders_and_nonstandalone_records(self):
        with self.assertRaises(ValueError):
            self.store.release_interrupted(self.rid, self.base)
        batch = self.base/'batches'/('b'*32)/'children'/'0'
        batch.mkdir(parents=True)
        for changes in ({'write': False}, {'status': 'succeeded'}, {'status': 'unknown'},
                        {'folder': str(batch.resolve())}, {'batch_id': 'b'*32}):
            with self.subTest(changes=changes), patch.dict(self.info, changes):
                self.save()
                with self.assertRaises(ValueError):
                    self.store.release_interrupted(self.rid, self.info['folder'])
        self.save()
        self.folder.rename(self.base/'previous')
        with self.assertRaises(ValueError):
            self.release()
        self.assertFalse(self.markers())

    def test_interrupted_without_proof_of_dead_owner_or_explicit_confirmation_stays_blocked(self):
        with patch('ac_batch._alive', return_value=True), self.assertRaises(ValueError):
            self.release()
        self.release()
        saved = json.loads(self.markers()[0].read_text(encoding='utf-8'))
        for item in ('{', json.dumps(dict(saved, confirmed_stopped=False)),
                     json.dumps(dict(saved, id='c'*32))):
            with self.subTest(item=item):
                self.markers()[0].write_text(item, encoding='utf-8')
                self.assertFalse(self.store.read(self.rid).get('write_released'))

    def test_concurrent_heartbeat_change_cannot_be_mistaken_for_success(self):
        def write_while_changed(path, value):
            self.heartbeat['at'] = time.time()
            self.save()
            cast.write_json_atomic(path, value)
        self.store.writer = write_while_changed
        with self.assertRaises(ValueError):
            self.release()
        self.assertFalse(self.store.read(self.rid).get('write_released'))

    def test_advanced_heartbeat_requires_new_confirmation_and_retains_previous_evidence(self):
        def advancing_writer(path, value):
            cast.write_json_atomic(path, value)
            self.heartbeat['at'] = time.time()
            self.save()
        with patch.object(self.store, 'writer', advancing_writer), self.assertRaises(ValueError):
            self.release()
        previous, = self.markers()
        original = previous.read_bytes()
        with self.assertRaises(ValueError):
            self.release()  # renewed heartbeat is still live
        with patch('ac_runs.time.time', return_value=self.heartbeat['at']+60):
            self.assertFalse(self.store.read(self.rid).get('write_released'))
            self.assertTrue(self.release()['write_released'])
            self.assertTrue(self.store.read(self.rid)['write_released'])
            with self.assertRaises(ValueError):
                self.release()  # same evidence cannot be confirmed twice
        self.assertEqual(len(self.markers()), 2)
        self.assertEqual(previous.read_bytes(), original)

    def test_new_record_binds_folder_identity(self):
        handle = self.store.create({'write': True, 'folder': str(self.folder.resolve())}, Redactor())
        handle.stop.set()
        handle.thread.join(timeout=3)
        self.assertFalse(handle.thread.is_alive())
        record = handle.path/'record.json'
        result = json.loads(record.read_text(encoding='utf-8'))
        identity = self.folder.stat()
        self.assertEqual(result['folder_identity'], [identity.st_dev, identity.st_ino])
        result.update(owner_pid=self.info['owner_pid'], started_at=self.info['started_at'])
        record.write_text(json.dumps(result), encoding='utf-8')
        (handle.path/'lease.json').write_text(json.dumps(self.heartbeat), encoding='utf-8')
        self.folder.rename(self.base/'previous')
        self.folder.mkdir()
        with self.assertRaises(ValueError):
            self.store.release_interrupted(result['id'], self.folder)

    def test_record_fields_cannot_authorize_release_or_override_later_heartbeat(self):
        self.info['write_released'] = True
        self.save()
        self.assertFalse(self.store.read(self.rid).get('write_released'))
        self.heartbeat['progress']['backend_pid'] = self.info['owner_pid']
        self.save()
        self.release()
        self.assertTrue(self.store.read(self.rid)['write_released'])
        marker = self.markers()[0].read_bytes()
        with self.assertRaises(ValueError):
            self.release()
        self.assertEqual(marker, self.markers()[0].read_bytes())
        self.heartbeat['at'] += 1
        self.save()
        self.assertFalse(self.store.read(self.rid).get('write_released'))
        self.heartbeat['at'] = time.time()
        self.save()
        latest = self.store.read(self.rid)
        self.assertEqual(latest['status'], 'running')
        self.assertFalse(latest.get('write_released'))
        self.assertNotEqual(self.cli('run', 'work', str(self.folder), 'task', '--to', 'one').returncode, 0)
