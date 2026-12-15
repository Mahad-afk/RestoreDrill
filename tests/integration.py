"""Opt-in real Docker integration; requires a trusted local PostgreSQL 17 image."""
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
import uuid

import restoredrill as rd


def docker(*args, **kwargs):
    return subprocess.run(['docker', *args], check=True, timeout=60, **kwargs)


class RealRestore(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.image = os.environ['RESTOREDRILL_TEST_IMAGE']
        if not rd.IMAGE.fullmatch(cls.image):
            raise ValueError('RESTOREDRILL_TEST_IMAGE must be a local image ID')
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.name = 'restoredrill-fixture-' + uuid.uuid4().hex
        created = docker('create', '--pull', 'never', '--name', cls.name, '--network', 'none',
                         '--memory', '1g', '--cpus', '1', '--pids-limit', '128',
                         '--security-opt', 'no-new-privileges', '--tmpfs',
                         '/var/lib/postgresql/data:rw,size=512m', '-e', 'PGDATA=/var/lib/postgresql/data',
                         '-e', 'POSTGRES_HOST_AUTH_METHOD=trust', '-e', 'POSTGRES_DB=drill',
                         cls.image, capture_output=True)
        cls.cid = created.stdout.decode().strip()
        cls.addClassCleanup(docker, 'rm', '-f', '-v', cls.cid)
        docker('start', cls.cid)
        for _ in range(60):
            result = subprocess.run(['docker', 'exec', cls.cid, 'pg_isready', '-h', '127.0.0.1',
                                     '-U', 'postgres', '-d', 'drill'], capture_output=True, timeout=5)
            if result.returncode == 0:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError('fixture startup timeout')
        docker('exec', cls.cid, 'psql', '-X', '-v', 'ON_ERROR_STOP=1', '-U', 'postgres', '-d', 'drill',
               '-c', 'CREATE TABLE orders(id integer PRIMARY KEY); INSERT INTO orders VALUES (1),(2);')
        cls.backup = Path(cls.tmp.name) / 'good.dump'
        with cls.backup.open('wb') as out:
            docker('exec', cls.cid, 'pg_dump', '-Fc', '-U', 'postgres', '-d', 'drill', stdout=out)

    def run_case(self, path, table='orders', rows=2):
        manifest = {'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                    'checks': [{'schema': 'public', 'table': table, 'rows': rows}]}
        result = rd.run_drill(path, manifest, self.image, trusted=True)
        self.assertEqual(result['cleanup'], 'removed', result)
        return result

    def test_real_success(self):
        self.assertEqual(self.run_case(self.backup)['status'], 'passed')

    def test_wrong_count(self):
        result = self.run_case(self.backup, rows=3)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['error'], 'application_check_failed')

    def test_missing_table(self):
        result = self.run_case(self.backup, table='absent')
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['error'], 'application_check_failed')

    def test_truncated_valid_magic(self):
        broken = Path(self.tmp.name) / 'broken.dump'
        broken.write_bytes(self.backup.read_bytes()[:32])
        result = self.run_case(broken)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['error'], 'restore_failed')


if __name__ == '__main__':
    unittest.main()
