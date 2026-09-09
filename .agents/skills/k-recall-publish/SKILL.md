---
name: k-recall-publish
description: Add or correct Korean phrasebook content in K-Recall through its revision-aware publishing client.
---

# Publish K-Recall content

Use `k-recall-publish` from the repository root. Read the maintained
[publishing guide](../../../README.md#publishing-client) and use `--help` for
the current command arguments. The corpus models in
[`schemas.py`](../../../src/k_recall/schemas.py) define field constraints.

Fetch the published corpus to a new draft. Change only the wording or entries
the user requested, set a concise `message`, and preserve stable IDs, references,
array ordering, optional-field absence, and all unrelated content. Preserve the
original wording unless the request changes it. Mark uncertain Korean content
with `unconfirmed: true` and tell the user what remains uncertain.

The local client reads the protected `.local/publish.env`. Hosted use supplies
`KRECALL_URL` and `KRECALL_TOKEN` through the existing client secret provisioning.
Never print the token or add it to a command argument, draft, or tracked file.
The user's existing publication authorization applies; do not introduce another
approval step.

Run this workflow. Add `--allow-deletions` to both validation and publication
only when the requested change intentionally removes a group or entry.

```sh
source .venv/bin/activate
draft_dir="$(mktemp -d)"
k-recall-publish fetch --output "$draft_dir/draft.json"
k-recall-publish validate "$draft_dir/draft.json"
k-recall-publish publish "$draft_dir/draft.json"
k-recall-publish fetch --output "$draft_dir/verified.json"
python - "$draft_dir/draft.json" "$draft_dir/verified.json" <<'PY'
import json
import sys
from pathlib import Path

submitted = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
published = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
assert submitted["corpus"] == published["corpus"]
PY
```
Validated: 2026-09-09, Darwin 24.6.0 arm64, zsh 5.9

On a conflict, keep the draft, fetch the current corpus to a different file,
and reconcile only the requested change before validating again. Never replace
`expected_revision` without reconciling the content.

If `publish` or `restore` reports an uncertain outcome, do not resend it. Fetch
to a new file and inspect `k-recall-publish revisions` to determine whether the
write committed, then reconcile from the observed head. Confirm every successful
publication with the fresh public fetch in the workflow above.
