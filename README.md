# K-Recall

K-Recall stores a versioned Korean phrasebook in PostgreSQL and exposes the
published corpus through a typed FastAPI endpoint. The current foundation is
read-only over HTTP. Owner authentication and publishing commands are pending.

## Local setup

Python 3.13 and PostgreSQL 16 binaries must be on `PATH`. The local command
creates a marked cluster under `.local/postgres`, listens only on
`127.0.0.1:55432`, and creates `k_recall_dev` plus `k_recall_test`. It does not
operate on another PostgreSQL service, including a service on port 5432.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
k-recall-local init
alembic upgrade head
k-recall seed
uvicorn k_recall.main:app
```

Open `http://127.0.0.1:8000/healthz` to check database and migration readiness.
Read the stored document at `http://127.0.0.1:8000/api/corpus`. Corpus responses
use `Cache-Control: no-store`. An empty migrated database returns 503 from the
corpus endpoint until `k-recall seed` runs.

The generated `.env` and `.local` files are ignored and use owner-only file
permissions. `k-recall-local init` leaves the cluster running and is safe to
repeat. It preserves the existing password, databases, `.env`, and corpus.

```sh
k-recall-local status
k-recall-local stop
k-recall-local start
```

Use a different loopback port when the default is occupied. Supply the same
port for every later command for that cluster.

```sh
k-recall-local init --port 55433
```

## Checks

Tests require the generated `DATABASE_URL` and `TEST_DATABASE_URL`. They refuse
to clean a database unless both URLs use the same endpoint and credentials and
the test database is exactly `k_recall_test`.

```sh
source .venv/bin/activate
ruff check .
ruff format --check .
pyright
pytest
alembic check
```
