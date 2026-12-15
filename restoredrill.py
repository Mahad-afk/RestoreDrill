"""Trusted custom-format backup drill; no external database targets."""
import argparse
import hashlib
import json
import re
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

MAX_BYTES = 64 * 1024 * 1024
IDENT = re.compile(r'[a-z_][a-z_0-9]{0,62}\Z')
IMAGE = re.compile(r'sha256:[0-9a-f]{64}\Z')
DIGEST = re.compile(r'[0-9a-f]{64}\Z')


class DrillError(Exception):
    pass


def contract(data):
    if not isinstance(data, dict) or set(data) != {'sha256', 'checks'}:
        raise DrillError('invalid_manifest')
    if not isinstance(data['sha256'], str) or not DIGEST.fullmatch(data['sha256']):
        raise DrillError('invalid_digest')
    checks = data['checks']
    if not isinstance(checks, list) or not 1 <= len(checks) <= 20:
        raise DrillError('invalid_checks')
    names = set()
    compiled = []
    for c in checks:
        if not isinstance(c, dict) or set(c) != {'schema', 'table', 'rows'}:
            raise DrillError('invalid_check')
        schema, table, rows = c['schema'], c['table'], c['rows']
        if not all(isinstance(x, str) and IDENT.fullmatch(x) for x in (schema, table)):
            raise DrillError('invalid_identifier')
        if type(rows) is not int or not 0 <= rows <= 10**9:
            raise DrillError('invalid_row_count')
        if (schema, table) in names:
            raise DrillError('duplicate_check')
        names.add((schema, table))
        compiled.append((f'{schema}.{table}', f'SELECT count(*) = {rows} FROM "{schema}"."{table}";'))
    return compiled


def _unique_object(pairs):
    """Build a JSON object while rejecting ambiguous duplicate keys."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate_manifest_key')
        result[key] = value
    return result


def load_manifest(path):
    """Read a bounded UTF-8 manifest and reject duplicate JSON keys."""
    with path.open('rb') as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError('manifest_too_large')
    return json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object)


def snapshot(source, target, expected):
    if not source.is_file():
        raise DrillError('archive_not_regular')
    digest = hashlib.sha256()
    size = 0
    with source.open('rb') as incoming, target.open('xb') as outgoing:
        first = incoming.read(5)
        if first != b'PGDMP':
            raise DrillError('not_custom_archive')
        for chunk in iter(lambda: incoming.read(1024 * 1024), b''):
            if size == 0:
                chunk = first + chunk
            size += len(chunk)
            if size > MAX_BYTES:
                raise DrillError('archive_too_large')
            digest.update(chunk)
            outgoing.write(chunk)
        if size == 0:
            raise DrillError('truncated_archive')
    if digest.hexdigest() != expected:
        raise DrillError('digest_mismatch')
    return size


def command(args, *, timeout=30, stdin=None, capture=False):
    # Never echo Docker stderr or restored records into reports.
    try:
        return subprocess.run(args, stdin=stdin if stdin is not None else subprocess.DEVNULL,
                              stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise DrillError('command_timeout') from exc
    except OSError as exc:
        raise DrillError('runtime_unavailable') from exc


def run_drill(backup, manifest, image, *, trusted=False, runner=command):
    report = {'version': 1, 'status': 'failed', 'stage': 'preflight', 'checks': [],
              'cleanup': 'not_needed', 'elapsed_seconds': 0.0}
    start = time.monotonic()
    name = 'restoredrill-' + uuid.uuid4().hex
    cid = None
    attempted = False
    stage = 'preflight'

    def docker(*args, **kwargs):
        return runner(['docker', *args], **kwargs)

    def require(result, code):
        if result.returncode != 0:
            raise DrillError(code)
        return result

    def sql(query):
        return require(docker('exec', '-e', 'PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=15000',
                              cid, 'psql', '-X', '-U', 'postgres', '-d', 'drill', '-Atq',
                              '-v', 'ON_ERROR_STOP=1', '-c', query, capture=True), 'query_failed').stdout.strip()

    try:
        if not trusted:
            raise DrillError('trusted_backup_required')
        if not isinstance(image, str) or not IMAGE.fullmatch(image):
            raise DrillError('local_image_id_required')
        checks = contract(manifest)
        with tempfile.TemporaryDirectory(prefix='restoredrill-') as directory:
            copy = Path(directory) / 'archive.dump'
            report['archive_bytes'] = snapshot(Path(backup), copy, manifest['sha256'])
            report['archive_sha256'] = manifest['sha256']
            report['image_id'] = image
            stage = 'create'
            # Inspect locally first; never pull, mount a host directory, or publish a port.
            require(docker('image', 'inspect', image), 'image_not_local')
            attempted = True
            created = require(docker('create', '--pull', 'never', '--name', name, '--label', f'io.restoredrill.run={name}',
                                     '--network', 'none', '--memory', '1g', '--cpus', '1',
                                     '--pids-limit', '128', '--security-opt', 'no-new-privileges',
                                     '--tmpfs', '/var/lib/postgresql/data:rw,size=512m',
                                     '-e', 'PGDATA=/var/lib/postgresql/data',
                                     '-e', 'POSTGRES_DB=drill', '-e', 'POSTGRES_HOST_AUTH_METHOD=trust',
                                     image, capture=True), 'create_failed')
            candidate = created.stdout.strip().decode('ascii', errors='replace')
            if not re.fullmatch(r'[0-9a-f]{64}', candidate):
                raise DrillError('invalid_container_id')
            cid = candidate
            stage = 'startup'
            require(docker('start', cid), 'start_failed')
            deadline = time.monotonic() + 60
            while True:
                # TCP avoids the entrypoint's temporary socket-only initialization server.
                ready = docker('exec', cid, 'pg_isready', '-h', '127.0.0.1', '-U', 'postgres', '-d', 'drill', timeout=5)
                if ready.returncode == 0:
                    break
                if time.monotonic() >= deadline:
                    raise DrillError('startup_timeout')
                time.sleep(0.5)
            version = sql('SHOW server_version_num;')
            # PostgreSQL 10+ encodes major * 10000 + minor (17.11 = 170011).
            if not version.isdigit() or not 170011 <= int(version) < 180000:
                raise DrillError('unsupported_postgres_version')
            report['server_version_num'] = int(version)
            stage = 'restore'
            restored_at = time.monotonic()
            with copy.open('rb') as stream:
                require(docker('exec', '-i', cid, 'pg_restore', '-U', 'postgres', '-d', 'drill',
                               '--exit-on-error', '--single-transaction', '--no-owner', '--no-privileges',
                               stdin=stream, timeout=120), 'restore_failed')
            report['restore_seconds'] = round(time.monotonic() - restored_at, 3)
            stage = 'application_checks'
            for label, query in checks:
                try:
                    passed = sql(query) == b't'
                except DrillError:
                    passed = False
                report['checks'].append({'table': label, 'passed': passed})
            if not all(c['passed'] for c in report['checks']):
                raise DrillError('application_check_failed')
            stage = 'snapshot_cleanup'
        # Do not report success until the temporary archive has been removed.
        report['status'] = 'passed'
        stage = 'complete'
    except DrillError as exc:
        report['error'] = str(exc)
    except (OSError, ValueError):
        report['error'] = ('snapshot_cleanup_failed' if stage == 'snapshot_cleanup'
                           else 'input_or_runtime_error')
    finally:
        report['stage'] = stage
        if attempted:
            # Only remove our known ID or a container with this exact run label.
            try:
                if cid is None:
                    found = docker('inspect', '--format', '{{index .Config.Labels "io.restoredrill.run"}} {{.Id}}', name, capture=True)
                    fields = found.stdout.decode('ascii', errors='replace').strip().split()
                    if found.returncode == 0 and len(fields) == 2 and fields[0] == name and re.fullmatch(r'[0-9a-f]{64}', fields[1]):
                        cid = fields[1]
                if cid is not None and docker('rm', '-f', '-v', cid).returncode == 0:
                    report['cleanup'] = 'removed'
                else:
                    report['cleanup'] = 'unconfirmed'
            except DrillError:
                report['cleanup'] = 'unconfirmed'
            if report['cleanup'] != 'removed':
                report['status'] = 'failed'
                report['cleanup_reference'] = name
        report['elapsed_seconds'] = round(time.monotonic() - start, 3)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('backup', type=Path)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--image', required=True, help='trusted local PostgreSQL 17 image ID')
    parser.add_argument('--trusted-backup', action='store_true')
    args = parser.parse_args()
    try:
        manifest = load_manifest(args.manifest)
    except (OSError, ValueError):
        print(json.dumps({'version': 1, 'status': 'failed', 'stage': 'manifest', 'error': 'invalid_manifest'}))
        return 1
    result = run_drill(args.backup, manifest, args.image, trusted=args.trusted_backup)
    print(json.dumps(result, indent=2))
    return 0 if result['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
