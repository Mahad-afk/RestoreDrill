import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import restoredrill as rd

IMAGE = 'sha256:' + 'a' * 64
CID = 'b' * 64


class FakeDocker:
    def __init__(self, fail=None, query=b't\n', version=b'170011\n'):
        self.fail = fail
        self.query = query
        self.version = version
        self.calls = []
        self.input = None

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        sub = args[1]
        if 'pg_restore' in args:
            self.input = kwargs['stdin'].read()
            sub = 'restore'
        elif 'psql' in args:
            sub = 'version' if args[-1] == 'SHOW server_version_num;' else 'query'
        elif 'pg_isready' in args:
            sub = 'ready'
        elif sub == 'image':
            sub = 'image'
        if self.fail == sub:
            return subprocess.CompletedProcess(args, 1, b'private data')
        if self.fail == 'timeout' and sub == 'restore':
            raise rd.DrillError('command_timeout')
        data = {'create': CID.encode(), 'version': self.version, 'query': self.query}.get(sub, b'')
        return subprocess.CompletedProcess(args, 0, data)


class DrillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'backup.dump'
        self.payload = b'PGDMPsynthetic bytes not a real archive'
        self.path.write_bytes(self.payload)
        self.manifest = {'sha256': hashlib.sha256(self.payload).hexdigest(),
                         'checks': [{'schema': 'public', 'table': 'orders', 'rows': 2}]}

    def run_fake(self, fake=None, **kwargs):
        fake = fake or FakeDocker()
        return rd.run_drill(self.path, self.manifest, kwargs.get('image', IMAGE),
                            trusted=kwargs.get('trusted', True), runner=fake)

    def test_pass_and_exact_bytes(self):
        fake = FakeDocker()
        result = self.run_fake(fake)
        self.assertEqual(result['status'], 'passed')
        self.assertEqual(result['cleanup'], 'removed')
        self.assertEqual(fake.input, self.payload)
        self.assertEqual(result['checks'], [{'table': 'public.orders', 'passed': True}])

    def test_no_ports_mounts_or_external_network(self):
        fake = FakeDocker()
        self.run_fake(fake)
        create = next(c for c in fake.calls if c[1] == 'create')
        self.assertEqual(create[create.index('--network') + 1], 'none')
        self.assertEqual(create[create.index('--pull') + 1], 'never')
        for option in ['-p', '--publish', '-v', '--volume', '--mount', '--privileged']:
            self.assertNotIn(option, create)

    def test_trust_required_no_docker_calls(self):
        fake = FakeDocker()
        self.assertEqual(self.run_fake(fake, trusted=False)['error'], 'trusted_backup_required')
        self.assertFalse(fake.calls)

    def test_image_tag_rejected(self):
        self.assertEqual(self.run_fake(image='postgres:17')['error'], 'local_image_id_required')

    def test_digest_mismatch(self):
        self.manifest['sha256'] = '0' * 64
        self.assertEqual(self.run_fake()['error'], 'digest_mismatch')

    def test_invalid_magic(self):
        self.path.write_bytes(b'not a dump')
        self.assertEqual(self.run_fake()['error'], 'not_custom_archive')

    def test_truncated_header(self):
        self.path.write_bytes(b'PGDMP')
        self.assertEqual(self.run_fake()['error'], 'truncated_archive')

    def test_size_bound(self):
        with patch.object(rd, 'MAX_BYTES', 10):
            self.assertEqual(self.run_fake()['error'], 'archive_too_large')

    def test_missing_file(self):
        self.path.unlink()
        self.assertEqual(self.run_fake()['error'], 'archive_not_regular')

    def test_image_missing(self):
        result = self.run_fake(FakeDocker(fail='image'))
        self.assertEqual(result['error'], 'image_not_local')
        self.assertEqual(result['cleanup'], 'not_needed')

    def test_start_error_cleanup(self):
        result = self.run_fake(FakeDocker(fail='start'))
        self.assertEqual(result['error'], 'start_failed')
        self.assertEqual(result['cleanup'], 'removed')

    def test_unsupported_version(self):
        result = self.run_fake(FakeDocker(version=b'170000'))
        self.assertEqual(result['error'], 'unsupported_postgres_version')
        self.assertEqual(result['cleanup'], 'removed')

    def test_version_boundaries(self):
        for version, expected in [(b'170010', 'failed'), (b'170011', 'passed'),
                                  (b'170012', 'passed'), (b'180000', 'failed')]:
            with self.subTest(version=version):
                self.assertEqual(self.run_fake(FakeDocker(version=version))['status'], expected)

    def test_restore_failure_cleanup(self):
        result = self.run_fake(FakeDocker(fail='restore'))
        self.assertEqual(result['error'], 'restore_failed')
        self.assertEqual(result['cleanup'], 'removed')
        self.assertNotIn('private data', str(result))

    def test_timeout_cleanup(self):
        result = self.run_fake(FakeDocker(fail='timeout'))
        self.assertEqual(result['error'], 'command_timeout')
        self.assertEqual(result['cleanup'], 'removed')

    def test_wrong_count(self):
        result = self.run_fake(FakeDocker(query=b'f\n'))
        self.assertEqual(result['error'], 'application_check_failed')
        self.assertFalse(result['checks'][0]['passed'])

    def test_missing_table(self):
        result = self.run_fake(FakeDocker(fail='query'))
        self.assertEqual(result['error'], 'application_check_failed')
        self.assertFalse(result['checks'][0]['passed'])

    def test_cleanup_failure_overrides_pass(self):
        result = self.run_fake(FakeDocker(fail='rm'))
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['cleanup'], 'unconfirmed')
        self.assertTrue(result['cleanup_reference'].startswith('restoredrill-'))

    def test_snapshot_cleanup_failure_overrides_pass(self):
        original = tempfile.TemporaryDirectory.__exit__

        def fail_after_cleanup(directory, *args):
            original(directory, *args)
            raise OSError('private temporary path')

        with patch.object(rd.tempfile.TemporaryDirectory, '__exit__', fail_after_cleanup):
            result = self.run_fake()
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['stage'], 'snapshot_cleanup')
        self.assertEqual(result['error'], 'snapshot_cleanup_failed')
        self.assertEqual(result['cleanup'], 'removed')
        self.assertNotIn('private temporary path', str(result))

    def test_create_failure_no_arbitrary_removal(self):
        fake = FakeDocker(fail='create')
        result = self.run_fake(fake)
        self.assertEqual(result['cleanup'], 'unconfirmed')
        self.assertFalse(any(c[1] == 'rm' for c in fake.calls))

    def test_extra_fields_rejected(self):
        self.manifest['database_url'] = 'not permitted'
        self.assertEqual(self.run_fake()['error'], 'invalid_manifest')

    def test_identifier_injection_rejected(self):
        self.manifest['checks'][0]['table'] = 'x; DROP TABLE orders'
        self.assertEqual(self.run_fake()['error'], 'invalid_identifier')

    def test_bool_not_integer(self):
        self.manifest['checks'][0]['rows'] = True
        self.assertEqual(self.run_fake()['error'], 'invalid_row_count')

    def test_duplicate_checks(self):
        self.manifest['checks'].append(self.manifest['checks'][0].copy())
        self.assertEqual(self.run_fake()['error'], 'duplicate_check')

    def test_empty_checks_rejected(self):
        self.manifest['checks'] = []
        self.assertEqual(self.run_fake()['error'], 'invalid_checks')

    def test_manifest_parser_rejects_duplicate_keys(self):
        path = Path(self.tmp.name) / 'manifest.json'
        digest = self.manifest['sha256']
        cases = [
            f'{{"sha256":"{digest}","sha256":"{digest}","checks":[]}}',
            f'{{"sha256":"{digest}","checks":[{{"schema":"public","table":"orders","rows":1,"rows":2}}]}}',
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                path.write_text(raw, encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'duplicate_manifest_key'):
                    rd.load_manifest(path)

    def test_manifest_parser_enforces_size_limit(self):
        path = Path(self.tmp.name) / 'manifest.json'
        path.write_bytes(b' ' * 65537)
        with self.assertRaisesRegex(ValueError, 'manifest_too_large'):
            rd.load_manifest(path)


if __name__ == '__main__':
    unittest.main()
