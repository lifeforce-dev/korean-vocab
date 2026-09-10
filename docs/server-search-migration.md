# Migrate existing revisions to server search

Apply migration `0002` and backfill historical revisions before enabling the
server-only reader. Use a compatible expansion build with the existing reader
throughout this procedure. Stop every legacy writer before the final cutover,
then start the current reader only after verification passes. Corpus JSON,
revision IDs, metadata, ordering, and the published head remain unchanged by
migration and backfill.

Three versions matter independently: Alembic schema `0002`, corpus schema `1`,
and materialization format `1`. A healthy database schema alone does not prove
that historical revisions or the current published head have complete search rows.

## Rehearse on the disposable database

Run commands from the repository root. Follow the [local setup](../README.md#local-setup)
first. Tests read protected configuration and reject cleanup unless
`TEST_DATABASE_URL` names `k_recall_test` at the same endpoint and credentials
as the separate application database. They destroy only that disposable test
database's contents. Run them without another test process using that database.

```sh
source .venv/bin/activate
python -m pytest tests/test_backfill.py::test_populated_0001_migration_backfill_and_json_compatibility tests/test_backfill.py::test_failed_0002_migration_preserves_0001_history_and_retries -q
```
Validated: 2026-09-10, IR-jrsanders-ML, zsh 5.9

The tests populate schema `0001` with several revisions, reordered groups and
entries, duplicate references, and optional fields. They apply `0002`, execute
the real backfill command, verify preserved source values from new transactions,
verify public JSON compatibility, and publish through the materializing writer.
A conflicting test table forces an upgrade failure; the test checks transactional
DDL rollback and a successful retry. Teardown leaves empty schema `0002`. The
successful rehearsal exercises corpus schema `1` and materialization format `1`.
These checks do not deploy or roll back an application release.

## Expand and backfill

Use the intended database through the deployment's existing secret configuration.
Do not paste credentials into commands or output. Record the application commit,
Python/PostgreSQL versions, target environment, command exit codes, and revision
boundaries in the release record.

1. **Confirm the schema and apply the reviewed additive migration.**
   Check `alembic current`. Run the following upgrade only when the current
   revision is `0001`. If it is already `0002`, skip the upgrade. Stop for any
   other state and resolve the migration history before continuing.

```sh
source .venv/bin/activate
alembic current
```
Validated: unvalidated (operator must confirm the target database)

   With the target confirmed at `0001`, apply its one reviewed successor.

```sh
source .venv/bin/activate
alembic upgrade +1
alembic current
```
Validated: unvalidated (operator must confirm target database and schema 0001)

2. **Deploy a compatible materializing writer with the legacy reader.**
   The accepted expansion build is commit
   `c5b55840e69290b50f9c167fcf59da96fdd2fdea`. It requires schema `0002` and
   materializes seed, publish, and restore transactions before advancing the
   head. Use this backfill release to run the management command. Keep the
   deployment's credentials and process configuration. Confirm new publications
   commit their derived rows and completion record together.

3. **Backfill existing history explicitly.**
   New compatible writers may continue publishing during this first pass.

```sh
source .venv/bin/activate
k-recall backfill-search
```
Validated: unvalidated (deployment database has not been changed)

The command captures the maximum committed revision ID once and processes IDs
in ascending order through that boundary. It prints each revision only after
its transaction commits, then prints the boundary and materialized/verified
totals. A newer publication does not extend the running pass. Each historical
revision has its own row lock and transaction; backfill never locks or advances
the published head.

## Finalize and verify cutover

1. **Stop every legacy writer process and scheduled job.**
   Check the deployment's actual processes, old releases, seed commands,
   publishing jobs, and restore jobs. Only compatible materializing writers
   may remain. A database query cannot prove that all old application processes
   have stopped. Record this operator check before claiming readiness.
2. **Run backfill again and record its final boundary.**
   Use the previous backfill command. Repeating it verifies completed revisions
   without rewriting derived values and builds only revisions with no derived
   rows or completion. Record the number after `Through revision`.
3. **Verify that boundary and the current head.**
   The following block reads the recorded boundary from standard input. Enter
   that positive integer when `read` waits. Revision bounds are at most
   `2147483647` and invalid bounds fail before any database connection.

```sh
source .venv/bin/activate
read -r backfill_boundary
k-recall backfill-search --through-revision "$backfill_boundary" --verify-only
```
Validated: unvalidated (requires the recorded deployment boundary and stopped legacy writers)

Verification inserts, updates, and deletes no data. It checks every historical
revision through the selected boundary, then checks the head observed at the
end even if its ID exceeds that boundary. Completed rows must have format `1`,
valid source JSON matching schema metadata, and matching source, completion,
and actual counts for all five derived tables. An empty head is not ready for
cutover. Verification does not authorize public access to historical revisions.

Deploy the current server-only reader after this verification. It has no browser
ranker or legacy-reader switch. A missing or incompatible materialized head
returns a readiness failure instead of empty results or a whole-corpus scan.

## Failed runs and rollback

A nonzero exit stops the pass. Earlier revision transactions remain committed;
the failing transaction rolls back. After a connection failure or interruption,
restore service and rerun the same command and boundary. Competing backfills
serialize on each source revision and verify the winner's completion.

Unsupported source schema or invalid metadata requires an explicit supported
conversion plan. Wrong materialization versions require a compatible build or
an explicit migration. Partial rows and mismatched counts require investigation
and a separate repair plan. Preserve the revision and its rows; this command
never deletes partial data or certifies conflicting rows. Do not enable the
server reader while any required verification fails.

Before cutover, rollback keeps the existing reader and a materializing writer
on schema `0002`. After cutover, restore the compatible materializing expansion
build named above through the existing deployment procedure, then repeat
completion verification using that release's command. Keep all persistent data
and credentials. Never downgrade the real database or restore a writer that
omits derived rows. The disposable tests verify JSON compatibility and
materializing publication. The deployment rollback itself remains unvalidated
until executed in that environment.
