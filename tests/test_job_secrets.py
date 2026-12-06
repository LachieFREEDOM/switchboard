"""All BSM reads are mocked; generated dummy values never become test fixtures."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from sb import backends as B, cli, core as C, job_secrets as JS

REPO = Path(__file__).resolve().parent.parent
import sys  # noqa: E402
sys.path.insert(0, str(REPO / 'tests'))
import sbfixture  # noqa: E402


class TestJobSecrets(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.policy = sbfixture.policy()
        (self.root / 'policy.json').write_text(json.dumps(self.policy))
        self.store = C.Store(str(self.root))
        self.names = ['example-api-token', 'GROQ_API_KEY']
        self.values = {name: uuid.uuid4().hex for name in self.names}
        self.master = uuid.uuid4().hex
        self.ids = {name: str(uuid.uuid4()) for name in self.names}
        self.calls = []
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {'BWS_ACCESS_TOKEN': self.master, 'UNRELATED_TOKEN': uuid.uuid4().hex}).start()
        patch.object(JS, '_run', side_effect=self.bws).start()
        patch.dict(B.ADAPTERS, {'script': B.Script(), 'codex': B.Codex()}).start()

    def bws(self, argv, env):
        self.calls.append(argv)
        self.assertEqual(set(env) - {'PATH', 'HOME', 'LANG', 'BWS_ACCESS_TOKEN'}, set())
        self.assertEqual(env['BWS_ACCESS_TOKEN'], self.master)
        self.assertNotIn(self.master, ' '.join(argv))
        if argv[0] == JS.BSM_PY:
            return SimpleNamespace(returncode=0, stdout=json.dumps(self.ids))
        self.assertEqual(argv[:3], ['bws', 'secret', 'get'])
        self.assertIn('--config-file', argv)
        name = next(n for n, sid in self.ids.items() if sid == argv[3])
        return SimpleNamespace(returncode=0, stdout=json.dumps({'key': name, 'value': self.values[name]}))

    def job(self, cmd, names=None, **kw):
        jid = self.store.submit('file', 'test job', cmd=cmd, backend='script',
                                secrets=names or self.names, **kw)
        return self.store.read(jid)

    def execute(self, meta):
        worker = C.Worker(str(self.root), policy=self.policy)
        return worker.execute(meta)

    def assert_disk_safe(self):
        for p in self.root.rglob('*'):
            if p.is_file():
                data = p.read_bytes()
                for value in [self.master, *self.values.values()]:
                    self.assertNotIn(value.encode(), data, str(p))

    def test_allowlist_rejects_before_creating_job(self):
        with self.assertRaisesRegex(JS.SecretError, 'not in policy secrets.injectable'):
            self.job('true', names=['unapproved'])
        self.assertEqual(self.store.list(), [])
        self.assertEqual(self.calls, [])

    def test_master_and_marker_names_rejected_even_if_allowlisted(self):
        for name in ['BWS_ACCESS_TOKEN', 'bws-access-token', 'SB_SECRETS_INJECTED']:
            with self.subTest(name=name), self.assertRaisesRegex(JS.SecretError, 'reserved'):
                JS.validate([name], {'secrets': {'injectable': [name]}})

    def test_invalid_and_colliding_env_names_rejected(self):
        for names in [['a-b', 'a_b'], ['123']]:
            with self.assertRaisesRegex(JS.SecretError, 'invalid or colliding'):
                JS.validate(names, {'secrets': {'injectable': names}})

    def test_cli_rejection_nonzero(self):
        with patch.object(cli, 'ROOT', str(self.root)), patch.object(C, 'ROOT', str(self.root)), \
             patch.object(cli, 'ensure_daemon'), patch('sys.stdin', io.StringIO()), \
             contextlib.redirect_stderr(io.StringIO()) as err:
            rc = cli.main(['submit', '--kind', 'file', '--cmd', 'true', '--secrets', 'nope'])
        self.assertEqual(rc, 2)
        self.assertIn('nope', err.getvalue())
        self.assertIn('injectable', err.getvalue())
        self.assertEqual(self.store.list(), [])

    def test_cli_stores_only_names(self):
        with patch.object(cli, 'ROOT', str(self.root)), patch.object(C, 'ROOT', str(self.root)), \
             patch.object(cli, 'ensure_daemon'), patch('sys.stdin', io.StringIO()), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            rc = cli.main(['submit', '--kind', 'file', '--cmd', 'true', '--backend', 'script',
                           '--secrets', ','.join(self.names), '--from', 'test'])
        self.assertEqual(rc, 0)
        self.assertEqual(self.store.read(out.getvalue().strip())['secrets'], self.names)
        self.assertEqual(self.calls, [])
        self.assert_disk_safe()

    def test_injection_survives_clean_env_and_redacts_all_saved_output(self):
        cmd = '''test -z "${BWS_ACCESS_TOKEN+x}" && test -z "${UNRELATED_TOKEN+x}" || exit 9
printf '%s\\n' "$SB_SECRETS_INJECTED"
printf '%s\\n' "$EXAMPLE_API_TOKEN" "$GROQ_API_KEY"
printf '%s\\n' "$GROQ_API_KEY" >&2'''
        meta = self.job(cmd)
        self.assertEqual(self.execute(meta), 'done')
        result = (self.root / 'jobs' / meta['id'] / 'RESULT.md').read_text()
        self.assertIn('EXAMPLE_API_TOKEN,GROQ_API_KEY', result)
        for name in self.names:
            self.assertIn(f'[REDACTED:{name}]', result)
        self.assertEqual(len(self.calls), 3)  # metadata + exactly the requested reads
        self.assertNotIn('EXAMPLE_API_TOKEN', JS.child_env())
        self.assert_disk_safe()

    def test_fetch_failure_stops_before_launch(self):
        meta = self.job('true')
        with patch.object(JS, '_run', side_effect=subprocess.TimeoutExpired('bws', 60)), \
             patch.object(B.subprocess, 'Popen') as launch:
            self.assertEqual(self.execute(meta), 'failed')
            launch.assert_not_called()
        result = (self.root / 'jobs' / meta['id'] / 'RESULT.md').read_text()
        self.assertIn('example-api-token', result)
        self.assert_disk_safe()

    def test_second_fetch_failure_does_not_launch_or_leak_partial_values(self):
        meta = self.job('true')
        original = self.bws
        def failed(argv, env):
            if self.ids['GROQ_API_KEY'] in argv:
                return SimpleNamespace(returncode=1, stdout=self.values['example-api-token'])
            return original(argv, env)
        with patch.object(JS, '_run', side_effect=failed), patch.object(B.subprocess, 'Popen') as launch:
            self.assertEqual(self.execute(meta), 'failed')
            launch.assert_not_called()
        self.assertIn('GROQ_API_KEY', (self.root / 'jobs' / meta['id'] / 'RESULT.md').read_text())
        self.assert_disk_safe()

    def test_missing_ambiguous_or_wrong_key_fails(self):
        for stdout in ['{}', 'not json', json.dumps({'key': 'wrong', 'value': uuid.uuid4().hex})]:
            with self.subTest(stdout=stdout), patch.object(JS, '_run', return_value=SimpleNamespace(returncode=0, stdout=stdout)):
                with self.assertRaisesRegex(JS.SecretError, 'example-api-token'):
                    JS.fetch(self.names, self.policy)

    def test_policy_is_rechecked_at_execution(self):
        meta = self.job('true')
        self.policy['secrets']['injectable'] = []
        with patch.object(B.subprocess, 'Popen') as launch:
            self.assertEqual(self.execute(meta), 'failed')
            launch.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_dedupe_distinguishes_secret_sets(self):
        args = dict(kind='file', prompt='same', cmd='true', dedupe_s=600)
        first = self.store.submit(**args, secrets=self.names)
        self.assertEqual(first, self.store.submit(**args, secrets=list(reversed(self.names))))
        self.assertNotEqual(first, self.store.submit(**args, secrets=[self.names[0]]))
        self.assertNotEqual(first, self.store.submit(**args))

    def test_json_escaped_values_and_overlaps_redact(self):
        values = {'first': uuid.uuid4().hex + '\n"', 'second': uuid.uuid4().hex}
        values['long'] = values['second'] + 'extra'
        token = JS._ACTIVE.set(values)
        try:
            text = ' '.join(values.values()) + json.dumps(values)
            safe = JS.redact(text)
            self.assertNotIn(values['second'], safe)
            self.assertNotIn(json.dumps(values['first'])[1:-1], safe)
            self.assertIn('[REDACTED:long]', safe)
        finally:
            JS._ACTIVE.reset(token)

    def test_codex_scoped_uses_stream_instead_of_raw_output_file(self):
        token = JS._ACTIVE.set(self.values)
        try:
            job = {'kind': 'coding', 'workdir': str(self.root), 'logdir': str(self.root)}
            adapter = B.Codex()
            with patch.object(B, 'which', return_value='codex'):
                self.assertNotIn('-o', adapter.argv(job, '', self.policy))
            stdout = json.dumps({'type': 'item.completed', 'item': {
                'type': 'agent_message', 'text': self.values[self.names[0]]}})
            out = self.root / 'codex.last.md'
            text, _, err = adapter.parse(job, stdout, '', str(out))
            self.assertIsNone(err)
            self.assertEqual(text, '[REDACTED:example-api-token]')
            self.assert_disk_safe()
        finally:
            JS._ACTIVE.reset(token)

    def test_timeout_output_is_redacted(self):
        meta = self.job('printf %s "$GROQ_API_KEY"; sleep 30')
        token = JS._ACTIVE.set(self.values)
        try:
            logdir = str(self.root / 'jobs' / meta['id'] / 'logs')
            result = B.Script().run(meta, '', '', self.policy, 0.1, logdir)
            self.assertTrue(result['timeout'])
            self.assertIn('[REDACTED:GROQ_API_KEY]', result['raw'])
            self.assert_disk_safe()
        finally:
            JS._ACTIVE.reset(token)

    def test_fanout_threads_keep_scoped_env_and_redaction(self):
        class Local(B.Script):
            def __init__(self, name):
                self.name = name
        adapters = {name: Local(name) for name in ('codex', 'grok')}
        self.policy['routes']['research'] = ['codex', 'grok']
        with patch.dict(B.ADAPTERS, adapters):
            jid = self.store.submit('research', 'test fanout', cmd='printf %s "$GROQ_API_KEY"',
                                    secrets=self.names, extra={'fanout': 2, 'fanout_merge': False})
            worker = C.Worker(str(self.root), policy=self.policy, adapters=adapters)
            self.assertEqual(worker.execute(self.store.read(jid)), 'done')
        for name in adapters:
            saved = (self.root / 'jobs' / jid / 'logs' / (name + '.stdout')).read_text()
            self.assertEqual(saved, '[REDACTED:GROQ_API_KEY]')
        self.assertEqual(len(self.calls), 3)  # fetched once, shared only with this job's threads
        self.assert_disk_safe()

    def test_worker_exception_log_is_redacted(self):
        meta = self.job('true')
        worker = C.Worker(str(self.root), policy=self.policy)
        with patch.object(worker, '_execute', side_effect=RuntimeError(self.values[self.names[0]])):
            self.assertEqual(worker.execute(meta), 'failed')
        self.assertIn('[REDACTED:example-api-token]', (self.root / 'logs' / 'worker.log').read_text())
        self.assert_disk_safe()

    def test_concurrent_jobs_have_separate_scopes(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        barrier = Barrier(2)
        def run(name):
            token = JS._ACTIVE.set({name: self.values[name]})
            try:
                barrier.wait(timeout=5)
                env = JS.child_env()
                self.assertEqual(len(env), 2)
                self.assertEqual(env['SB_SECRETS_INJECTED'], name.upper().replace('-', '_'))
                return JS.redact(self.values[name])
            finally:
                JS._ACTIVE.reset(token)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, self.names))
        self.assertEqual(results, [f'[REDACTED:{n}]' for n in self.names])
        self.assertEqual(JS.child_env(), {})

    def test_metadata_lookup_uses_no_secret_values(self):
        import runpy
        import sys
        secret_id = uuid.uuid4()
        metadata = SimpleNamespace(data=SimpleNamespace(data=[SimpleNamespace(
            key=self.names[0], id=secret_id)]))
        with patch.dict(sys.modules, {'bitwarden_sdk': SimpleNamespace(
                BitwardenClient=lambda settings: client, client_settings_from_dict=lambda data: data,
                DeviceType=SimpleNamespace(SDK=1))}), \
             patch.object(subprocess, 'run', return_value=SimpleNamespace(returncode=0,
                stdout=json.dumps([{'organizationId': str(uuid.uuid4())}]))) as bws, \
             patch.object(sys, 'argv', ['bsm_identifiers.py', self.names[0]]), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            from unittest.mock import Mock
            client = Mock()
            client.secrets.return_value.list.return_value = metadata
            runpy.run_path(str(REPO / 'tools' / 'bsm_identifiers.py'), run_name='__main__')
        self.assertEqual(json.loads(out.getvalue()), {self.names[0]: str(secret_id)})
        self.assertEqual(bws.call_args.args[0][:3], ['bws', 'project', 'list'])
        client.secrets.return_value.get.assert_not_called()
        client.auth.return_value.login_access_token.assert_called_once_with(self.master)
        self.assert_disk_safe()

    def test_ambiguous_identifier_does_not_fetch_values(self):
        with patch.object(JS, '_run', return_value=SimpleNamespace(returncode=0,
                stdout=json.dumps({self.names[0]: None}))) as read:
            with self.assertRaisesRegex(JS.SecretError, self.names[0]):
                JS.fetch(self.names, self.policy)
            self.assertEqual(read.call_count, 1)

    def test_remote_routes_do_not_silently_drop_secrets(self):
        for backend in ['cursor_cloud', 'groq']:
            with self.assertRaisesRegex(ValueError, 'local child-process'):
                self.store.submit('coding', 'test', secrets=self.names, backend=backend)
        order = C.route({'kind': 'coding', 'secrets': self.names}, self.policy, self.store.ledger, check_auth=False)
        self.assertIn('local child-process', dict(order)['cursor_cloud'])


if __name__ == '__main__':
    unittest.main()
