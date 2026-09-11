# PostgreSQL 18 baseline

Use PostgreSQL 18 for new local environments, test databases, and the Render
database. Select PostgreSQL 18 when creating the hosted database, in the same
region as its web service, and configure the service's `DATABASE_URL` through
its secret settings. Render supports PostgreSQL 18; the hosted deployment
remains unvalidated until it is provisioned and tested.
See [Render database setup](https://render.com/docs/postgresql-creating-connecting).

## Local binaries and data

Put the complete PostgreSQL 18 bin directory first on `PATH` before running
the [local setup commands](../README.md#local-setup). `k-recall-local` resolves
`pg_ctl` and verifies its sibling `initdb` and `postgres` executables. All three
must report major version 18. A different `postgres` or `initdb` elsewhere on
`PATH` cannot replace those siblings.

New clusters use UTF8, deterministic C locale, SCRAM authentication for local
and host connections, and loopback binding. They retain PostgreSQL 18's default
enabled data checksums. The local manager verifies both the ownership marker
and the actual `PG_VERSION` file before operating on an initialized cluster.
An interrupted fresh initialization can be retried when its data directory is
absent or empty; nonempty partial data requires inspection.
See [PostgreSQL 18 release notes](https://www.postgresql.org/docs/18/release-18.html).

## Drivers and database access

The declared asyncpg 0.31 and psycopg2 2.9.12 drivers support PostgreSQL 18.
The application uses asyncpg through SQLAlchemy; Alembic and local management
use psycopg2. No dependency change is needed for this baseline.
See [asyncpg support](https://magicstack.github.io/asyncpg/current/) and
[psycopg release notes](https://www.psycopg.org/docs/news.html).

Keep the existing parameterized queries, transaction boundaries, and bounded
SQLAlchemy pool with connection checks and recycling. The default pool allows
five connections plus five overflow connections per web process. Account for
every web process and management connection when sizing the hosted database's
connection limit. SCRAM remains the local authentication method; PostgreSQL
18 deprecates MD5 authentication. This baseline adds no extensions, UUID
changes, schema revisions, or speculative database tuning.

Tests verify `server_version_num` is at least `180000` and below `190000`
before their first destructive migration. Existing endpoint, credential, and
`k_recall_test` name checks still apply. This test requirement does not add an
application runtime rejection of otherwise compatible remote databases.

## Existing PostgreSQL 16 databases

Updating the application or installing PostgreSQL 18 binaries does not migrate
a PostgreSQL 16 data directory. Existing data, credentials, and services remain
in place. The updated local manager refuses legacy markers or mismatched data
versions, including for `status` and `stop`. Use the existing PostgreSQL 16
service management procedure for those clusters until an engine migration is
planned. Do not rewrite the marker or `PG_VERSION` to bypass the refusal.

A major upgrade requires a separate plan with a verified backup, a rehearsed
dump/restore or `pg_upgrade`, and explicit cutover and rollback steps.
`pg_upgrade` requires matching checksum settings, so account for the old
cluster's setting and PostgreSQL 18's new initialization default in that plan.
See [major-version upgrades](https://www.postgresql.org/docs/18/upgrading.html).

Alembic schema `0002` and the historical revision backfill are separate from
the PostgreSQL engine version. An engine upgrade does not perform that
backfill, and applying `0002` does not upgrade PostgreSQL. Follow the
[server-search migration](server-search-migration.md) for schema and content
readiness. Historical command validation records describe their original runs;
they do not certify a PostgreSQL 18 deployment or an existing-data upgrade.
