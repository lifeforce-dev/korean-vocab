# K-Recall

K-Recall stores a versioned Korean phrasebook in PostgreSQL and exposes the
published corpus through a typed FastAPI endpoint. Public readers need no account.
The owner can validate, publish, inspect history, and restore through the JSON API.

## Local setup

Python 3.13 and the complete PostgreSQL 18 bin directory must be on `PATH`.
Put that directory first so `pg_ctl`, `initdb`, and `postgres` come from the
same installation. On macOS with Homebrew PostgreSQL 18 already installed,
run this from the repository root before setup:

```sh
export PATH="$(brew --prefix postgresql@18)/bin:$PATH"
pg_ctl --version
initdb --version
postgres --version
```
Validated: 2026-09-10, IR-jrsanders-ML, zsh 5.9 (PostgreSQL 18.6)

Updating the app does not upgrade an existing PostgreSQL 16 data directory.
The local commands preserve it and refuse to operate on it. Plan a separate
backed-up engine migration before reusing its data. See the
[PostgreSQL 18 baseline](docs/postgresql18.md) for local and Render requirements.

For a fresh setup, run the following from the repository root. The local command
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
uvicorn k_recall.main:app --workers 1 --no-proxy-headers --no-access-log
```
Validated: unvalidated (fresh local setup requires an empty project-owned cluster)

Keep Uvicorn in the foreground and stop it with Ctrl+C. Open
`http://127.0.0.1:8000/` after it starts. An existing database at migration
`0001` must complete the [server-search migration](docs/server-search-migration.md)
before this server-only reader starts. Open `/healthz` to check database and
migration readiness, or `/api/corpus` to read the stored document. Corpus and
reader responses use `Cache-Control: no-store`. An empty migrated database
returns 503 until `k-recall seed` runs.

The reader requests each search from the current published revision. Its URL
keeps `q`, `group`, and `page`, and a page contains at most 30 phrases by
default. Scrolling to the end of the loaded phrases, or activating the
**More phrases** link, requests the next page and appends it after the last
loaded phrase; the URL, history, search text, and category do not change.
Without JavaScript, a page after the first shows **First page** and
**Previous page** links above the first group, and any page with more phrases
after it ends with a **More phrases** link.
The header above the phrases shows the published revision's phrase total as
`N words`. Group and result counts are omitted. Related phrase links use
`/entries/{entry_id}` so they work without JavaScript. A raw `#entry-id` hash
can select a phrase already on the loaded page. JavaScript requests an off-page
target, but a raw off-page hash cannot work without JavaScript because the
browser does not send fragments to the server.

If the network fails, the loaded page remains readable. New searches and
off-page raw-hash navigation remain unavailable until the connection returns.
Browser Find and print operate on the phrases in the loaded page only. Use
**Refresh words** to request the current revision. When a deployment changes
the bundled CSS or JavaScript, the next reader request reloads the complete
page with new asset URLs, preserving the requested search and category.
HTMX requests carry the page's `X-Asset-Version`; missing or outdated versions
receive `HX-Redirect` so an open tab cannot combine new markup with old styles.

The generated `.env` and `.local` files are ignored and use owner-only file
permissions. `k-recall-local init` leaves a PostgreSQL 18 cluster running and is
safe to repeat for that cluster. It preserves the existing password, databases,
`.env`, and corpus.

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

## Owner credentials and API

After local initialization, run `k-recall-local credentials` from the project
directory. It generates a token from 32 random bytes and writes the client token
and `http://127.0.0.1:8000` to ignored `.local/publish.env`. It appends only
`PUBLISH_TOKEN_SHA256` to `.env`, preserving existing database settings and bytes.
Both files have mode 0600 before any new secret is written. The command never
prints the token. Restart the application to load the server digest.

Repeating the command verifies the existing pair without changing it. Missing,
malformed, duplicate, or mismatched credentials require explicit repair. The
command refuses symlinks and never silently rotates credentials. For an explicit
local rotation, stop the app, remove only `PUBLISH_TOKEN_SHA256` from `.env`, remove
`.local/publish.env`, run the credentials command, and restart. Preserve the
database settings. On a hosted service, generate a fresh random token with at least
32 bytes of entropy, replace the configured digest and client token through their
secret stores, and restart the service.

Clients send `Authorization: Bearer TOKEN`, with the token read from their
protected configuration. Never put it in a URL, a draft, source code, browser
storage, or a command argument. Write requests require `Content-Type:
application/json`; cross-origin browser writes are rejected and no permissive
CORS is enabled. The server stores only a `SecretStr` digest. Missing or invalid
server configuration returns 503; missing or incorrect client credentials return
401 with `WWW-Authenticate: Bearer`.

## Publishing client

Run `k-recall-publish` from the project directory. It reads `.local/publish.env`
by default; the file must be regular, must not be a symlink, and must have no
group or other permissions. `KRECALL_URL` and `KRECALL_TOKEN` environment values
override matching file values. Public `fetch` needs only the URL. Every owner
command also needs the token. Hosted publishing uses the same variables through
the existing client-side secret provisioning; keep the token out of command
arguments and logs.

Fetch a new draft before each edit. Fetch refuses to replace an existing path
unless `--overwrite` is explicit. The draft contains exactly
`expected_revision`, `corpus`, and `message`; deletion permission belongs only
on the command line.

```sh
source .venv/bin/activate
k-recall-publish fetch --output draft.json
k-recall-publish validate draft.json
k-recall-publish publish draft.json
k-recall-publish fetch --output verified.json
k-recall-publish revisions --limit 20
```
Validated: unvalidated (illustrative draft paths)

Use `--allow-deletions` on both `validate` and `publish` when the requested edit
intentionally removes a group or entry. Restore requires an explicit target,
current expected revision, and message:

```sh
k-recall-publish restore 3 --expected-revision 7 --message "Restore revision 3"
```
Validated: unvalidated (illustrative revision IDs)

All successful commands print one JSON value. Diagnostics use stderr and a
nonzero status. A conflict reports the current revision; fetch it to a new file,
reapply only the requested change, then validate again. If `publish` or `restore`
times out or returns an invalid success response, do not resend it. Fetch to a
new file and inspect `revisions` first because the server may have committed the
write.

| Method and path | Request and response |
| --- | --- |
| `POST /api/publishing/validate` | `expected_revision`, `corpus`, `message`, optional `allow_deletions` defaulting to false. Checks the entire batch without writing. |
| `POST /api/publishing/publish` | Same request. Publishes one immutable revision when content changes. |
| `GET /api/publishing/revisions` | Metadata in `revisions`, newest first. `limit` defaults to 20 and is at most 100; `before_id` is exclusive. |
| `GET /api/publishing/revisions/{id}` | Metadata plus the stored `corpus`. Owner authentication is required even for historical content. |
| `POST /api/publishing/restore` | `expected_revision`, historical `revision`, and `message`. Validates historical content and appends a revision with `restored_from_id`. |

Read the base revision and full corpus from public `GET /api/corpus` before editing.
The request schemas are defined in `src/k_recall/schemas.py`. Revision IDs are
positive integers at most 2147483647; messages are strict strings of at most 500
characters. Bodies are limited to 2 MiB, including uploads without Content-Length.
Strings, optional-field absence, and array ordering are preserved.

Use `group` for a broad category button and optional `tags` for searchable
subcategories, such as `"tags": ["fruit", "food"]`. Tags appear under the
English meaning and match searches with or without a category filter. They
use the same case, spacing, and Korean normalization as the word fields.
Matching one tag exactly ranks before partial meaning matches. Tags do not
create additional category buttons. Apply migration `0004` before deploying
this reader or publishing tags; entries without tags remain valid.

Examples display the target word in the entry's category color. By default,
the reader matches the entry's `hangul`, including forms separated by `/`.
For shortened or conjugated forms, set the usage's optional `focus` list to
the exact text to color. For example, `"focus": ["\uB9DE\uB2E4"]` selects matda
in an example for maja. Every selected form must occur in that usage's `example`.
An explicit list replaces automatic matching; include every form that should
receive color in that example. The reader colors every occurrence and prefers
the longest form when selections overlap. Keep `example` as plain text.

Apply Alembic migration `0003` before running this reader or publishing `focus`
selections. Existing published text remains unchanged; add selections to those
entries through a new publication. Updating the packaged seed does not replace
an existing published corpus.

Validate, publish, and restore return `revision`, `added`, `updated`, `deleted`,
and `unchanged`. Counts combine group and entry changes by stable ID. Reordering
groups or entries creates a revision even when these counts are zero. Identical
content returns `unchanged: true` without adding history, regardless of the message.
Successful validation and unchanged writes return 200; changed writes return 201.

Deleting groups or entries requires `allow_deletions: true`. An explicit restore
authorizes the deletions needed to reproduce the historical content. Stale writes
return 409 with `current_revision`, including when content is identical. Reconcile
the edit against that revision before sending another write. Missing historical
revisions return 404, unsupported or invalid historical content returns 409,
schema errors return 422, oversized bodies return 413, and wrong media types
return 415. Database failures return a sanitized 503 and roll back the transaction.
All owner API responses use `Cache-Control: no-store` and a restrictive CSP.
The next public page, HTMX refresh, or corpus request sees each committed change.

Run one web process with `--no-proxy-headers --no-access-log`, as shown above.
The auth limiter uses the actual transport peer, and raw query strings must not
be copied into access logs. There is no trusted proxy configuration. If deploying
behind a proxy, its connections share a peer limit until explicit proxy trust is
configured and verified. The limiter permits at most 20 failed attempts per peer
and 1000 globally in a sliding 60-second window, with at most 1000 retained peers.
Success clears that peer's failures; global failures remain until they expire.
Exhaustion returns 429 with `Retry-After`, including for valid credentials until
the window permits another attempt. A process restart clears the in-memory limits.

## Checks

Tests require the generated `DATABASE_URL` and `TEST_DATABASE_URL`. They refuse
to clean a database unless both URLs use the same endpoint and credentials and
the test database is exactly `k_recall_test`. Before any migration or cleanup,
the fixture also requires the target server to be PostgreSQL 18.

```sh
source .venv/bin/activate
npm install
ruff check .
ruff format --check .
pyright
pytest --tb=short
alembic check
npm run lint:css
pre-commit run --all-files
```
Validated: unvalidated (requires configured local test databases and Chrome)

The browser tests use the installed Google Chrome release through Playwright.
They start the real application against the guarded `k_recall_test` database.
