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

## Write for conversation

The book teaches Korean the user can speak with Koreans in their twenties and
thirties. Use the everyday casual form as an entry's `hangul`, unless the
expression's purpose calls for polite speech, such as addressing a stranger.
Keep dictionary and written-only forms in `notes.breakdown` or `notes.extra`,
with their meaning and context. Do not make them the headword.

Read a few established entries in the fetched corpus before drafting, such as
`jeogiyo` and `geuraeseo` when present. Match their concrete situations and
useful conversational detail. They are writing examples, not authorities for
pronunciation or word origins.

- Organize `usages` around situations or intentions: "checking on a friend,"
  "turning down plans," or "calling a server." Each row should teach a distinct
  use, meaning, or change in tone through a short, natural example. Let the
  expression determine the number of rows; do not invent uses to fill a quota.
- Include the everyday casual and polite equivalents where both are natural.
  Show the actual forms once in a usage aside or `notes.extra`. Use a separate
  polite example when its situation adds something worth teaching. Do not
  duplicate every sentence with a different ending or organize an ordinary
  entry into a conjugation table. If the expression does not change with speech
  level, explain how the surrounding sentence supplies politeness. Do not
  manufacture a casual equivalent that changes the expression's purpose.
- Use `aside` for something the translation cannot show: who you are speaking
  to, an understood subject, a gesture, or how a rising voice changes the intent.
  Leave it out when the label and translation already explain the example.
- Set a usage's `focus` to the exact text that should receive color when the
  headword changes form or would match unrelated letters. This matters for
  particles, endings, and contractions. Every selection must occur in `example`.
- Keep `notes.breakdown` short: meaningful parts, plain English meanings, and
  only the grammar needed to understand the spoken form. Use `notes.tone` for
  what delivery changes or how the phrase may sound to the listener. Use
  `notes.extra` for useful alternatives or recognition cues. Explain each fact
  once across examples and notes; leave out fields that add no useful detail.
- Link existing `related` or `confusable` entries when the connection helps the
  learner choose or recognize a phrase. Explain the distinction, such as sound,
  meaning, or audience, instead of supplying links alone.

Keep different Korean words in separate entries when they merely share an
English translation. Related uses of the same Korean word can share an entry.
Reuse the small set of broad `group` categories shown as buttons. Keep
Connecting thoughts as a main category alongside word types and expressions.
Put narrower topics such as greetings, health, pointing, or fruit in `tags`;
they are searchable subcategories and do not need their own buttons. Preserve
useful former category names as tags when consolidating groups. Use `heardAs`
for sound spellings and `gloss` for meaning, keeping topic labels in `tags`.
Put a shared English meaning in each relevant `gloss` or example translation
so an ambiguous search such as "cold" can find every applicable entry.

Before publishing, read each changed entry as a learner: can you tell when to
say it, how to change politeness, and what each example adds? Remove repeated
lessons, explanations that only restate the translation, and unsupported claims
about pronunciation or origins. Shorter entries are appropriate for simpler
expressions.

## Publish and verify

Publish to the hosted book. Publish to a local server only when the user asks
for one, in words like "local", "localhost", or "just testing".

The client reads `.local/publish.env` by default, and that file sets
`KRECALL_URL=http://127.0.0.1:8000`, so a run that sets nothing else writes to
the `k_recall_dev` database that no reader opens, and only while a local
`uvicorn` process is running. The hosted `KRECALL_URL` and `KRECALL_TOKEN` are
in the protected `.local/publish.render.env`; the workflow below loads them
into the environment, where they override the file values. Never print the
token or add it to a command argument, draft, or tracked file. The user's
existing publication authorization applies; do not introduce another approval
step.

Run this workflow. Add `--allow-deletions` to both validation and publication
only when the requested change intentionally removes a group or entry.

```sh
source .venv/bin/activate
set -a
. .local/publish.render.env
set +a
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
Validated: 2026-09-14, Darwin 24.6.0 arm64, zsh 5.9

On a conflict, keep the draft, fetch the current corpus to a different file,
and reconcile only the requested change before validating again. Never replace
`expected_revision` without reconciling the content.

If `publish` or `restore` reports an uncertain outcome, do not resend it. Fetch
to a new file and inspect `k-recall-publish revisions` to determine whether the
write committed, then reconcile from the observed head. Confirm every successful
publication with the fresh public fetch in the workflow above.
