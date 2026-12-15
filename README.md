# RestoreDrill — research prototype

Verify a trusted PostgreSQL custom-format backup in a disposable database, check required table row counts, record evidence and remove the temporary resources. This is not a backup engine, production recovery tool, or proof of RPO/RTO.

## Run

Python 3.10+, local Docker and a trusted official PostgreSQL 17 image (17.11 or later in the 17.x series). No third-party Python packages.

```sh
python -m unittest discover -s tests -v
docker pull postgres:17
export RESTOREDRILL_TEST_IMAGE=$(docker image inspect postgres:17 --format '{{.Id}}')
PYTHONPATH=. python tests/integration.py -v
python restoredrill.py backup.dump manifest.json --image "$RESTOREDRILL_TEST_IMAGE" --trusted-backup
```

Use an independently recorded SHA-256 and known row counts in a manifest shaped like examples/manifest.json. Only lower-case identifiers and nonnegative integer counts are accepted. The manifest is limited to 64 KiB, with duplicate keys rejected; archive size is limited to 64 MiB. The exact hashed snapshot is restored. A matching hash does not authenticate its source.

Exit 0 means restore, all checks, temporary archive cleanup and container cleanup succeeded. Exit 1 means failure. JSON records archive digest, image ID, server version, stage, check results and timings, but no row contents or raw Docker stderr. Schema names and hashes may still be sensitive. Counts alone are not full application integrity.

## Security boundary

Only use trusted backups, images and a trusted local Docker host. PostgreSQL archives can execute arbitrary code chosen by the source superuser. Network isolation, no host binds or exposed ports, temporary storage, resource limits and no-new-privileges reduce risk; they are NOT a malicious-code sandbox. Never restore untrusted dumps or run on production. The entrypoint may initially run as root, with local trust authentication limited to the isolated database. Owner and ACL restoration are excluded. Temporary deletion is not secure erasure. Crashes or daemon failures can leave resources; unconfirmed cleanup fails the drill.

## Problem and evaluation

Small app maintainers may have a backup without evidence it restores correctly. PostgreSQL's [pg_restore documentation](https://www.postgresql.org/docs/17/app-pgrestore.html) describes logical restoration and its trust boundary; [pgBackRest](https://pgbackrest.org/user-guide.html) already provides mature physical backup and restore tooling. This prototype explores application-specific checks after a logical restore, not novelty or a replacement for existing tools. [Disaster recovery research](https://doi.org/10.1109/ISCC47284.2019.8969658) investigates recovery metrics in another setting; results do not transfer directly.

Baseline: manually restore a synthetic backup, verify counts, and remove the database. Compare false passes, missed failures, cleanup failures and elapsed time. No external pilot or production backup is included. The four real integration cases cover successful restore, mismatched count, missing table and truncated archive; unit tests simulate Docker calls.

## Progress — 2026-12-14

Resumed the preserved December 14 source; 25 local unit tests passed before importing to GitHub. Real PostgreSQL tests were not executed locally because Docker and PostgreSQL are unavailable. GitHub CI must pass the real synthetic-restore suite before merging this initial implementation. No release is claimed yet.

First remote CI run passed all 25 unit tests but rejected the real PostgreSQL image before restoring: the patch-version encoding was incorrect (17.11 is 170011, not 171100). Corrected the encoding without lowering the minimum and added boundary regressions. All 26 local unit tests passed. [PR CI run 49316923694](https://github.com/Mahad-afk/RestoreDrill/actions/runs/49316923694) at `976f038` subsequently passed 26 unit tests and four real synthetic Docker/PostgreSQL 17 cases on Python 3.12: successful restore, wrong row count, missing table and truncated archive. Python 3.10 and production recovery have not been verified.

## Progress — 2026-12-15

Prevent a false pass when deleting the temporary archive fails after database checks. Add a regression for this path and require explicit failed status in all three negative real integration cases. Docker cleanup remains mandatory. The revised head requires its own CI evidence before integration. No dashboard, monitoring, public deployment or production pilot is established.
