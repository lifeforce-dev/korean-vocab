# Korean phrase reference — build brief

## What this is

A single-page, static HTML/CSS/JS reference for Korean words and phrases I've picked up by ear. It is stored in a git repo, opened via `file://` on several PCs, and optionally published with GitHub Pages. No build step, no framework, no bundler, no dependencies.

## Who uses it and how

Me. I have ADHD, I read slowly, and I'm looking things up in a hurry. Two lookup patterns:

1. **I have the word or the sound of it.** "What was 확실히 again?" / "that thing that sounded like *kulonikka*."
2. **I have the meaning or the job it does.** "What's the word for 'then / in that case'?" / "the affirmative reaction one."

I want the answer readable in under one second of looking. I don't want to click or toggle anything to see it.

## Non-negotiables

- **Progressive disclosure through visual weight, not toggles.** Every entry renders three tiers. All three are always visible. Tier 3 is dimmed (lower contrast, smaller type), never collapsed by default.
- **Group by conversational function, not alphabetically.** Alphabetical is useless when I don't know the spelling.
- **Search matches how I heard the word**, not only correct romanization.
- **Opens from `file://` with data rendered.** No `fetch()` for data — Chrome blocks it on local files.
- **Convert `words.md` to `data.js` verbatim.** Don't paraphrase, shorten, or "improve" the explanations. The wording is the content.

## Files

```
index.html   — markup + CSS + JS. One file is fine; splitting into styles.css / app.js is also fine.
data.js      — `window.GROUPS = [...]; window.ENTRIES = [...]` — the only file I edit day to day.
words.md     — source content and schema reference. The app reads data.js; words.md stays as documentation.
README.md    — how to add a word, in three lines.
```

## Data model

Every entry in `data.js`:

```js
{
  id: "geureonikka",                 // slug, unique, used by related/confusable links
  hangul: "그러니까",
  roman: "geureonikka",              // Revised Romanization
  heardAs: ["kulonikka", "kulo nikka", "keulonikka"],  // my ear-spellings; searchable
  gloss: "so / that's why / I mean", // ≤ 6 words of plain English. This IS the answer.
  group: "connectors",               // one of the group ids below
  usages: [
    {
      label: "agreement",            // 1–2 words naming the use
      example: "아 그니까~",           // Korean
      translation: "right?? exactly",
      aside: "very common between friends"   // optional, one clause
    }
  ],
  notes: {
    breakdown: "그러- (so / like that) + -니까 (because)",   // optional
    tone: "drawn-out = agreement; short and sharp = frustration",  // optional
    related: ["geuraeseo", "geureom"],       // entry ids; render as links that scroll to the target
    confusable: ["jagiya"],                  // entry ids; sounds alike, means something else
    extra: "Casual speech shortens it to 그니까 (geunikka)."   // optional, one or two sentences
  },
  added: "2026-09-08",
  unconfirmed: false   // true = best guess for a sound I heard; render a small "best guess" marker
}
```

Groups are a fixed list with a display order, a name, and a one-line description. They are defined in `data.js` as `window.GROUPS`. The group ids and descriptions are in `words.md`.

## Layout

### Page

- Sticky top bar: search input, then group filter chips. `/` focuses search. `Esc` clears it and blurs.
- Below the bar: groups in defined order. Each group renders its name, its one-line description, its entry count, then its entries.
- When search is active, render a single flat ranked list (see Search) with each entry's group name shown small. When search is empty, render the grouped view.
- Group chips and search combine (chip filters the search results).
- Related/confusable links scroll to the target entry and highlight it briefly. Don't build a separate "clusters" section; the links do that job.
- Empty result state: "No match for '{query}'. Try a different spelling of how it sounded."

### Entry — three tiers, all visible

**Tier 1 — the answer.** Hangul large, romanization beside it, gloss on the next line. This tier must be readable at a glance while scrolling. Show `heardAs` small, near the romanization — seeing my own spelling next to the real one is how the association sticks.

**Tier 2 — usages.** One row per usage: label, Korean example, translation, aside. Smaller than tier 1, full contrast. Align the four columns across rows within an entry so the eye can scan down the label column.

**Tier 3 — notes.** Breakdown, tone, related/confusable links, extra. Dimmed: reduced contrast and size, still readable (WCAG AA). Never hidden.

Rough shape:

```
그러니까  geureonikka                             connectors
so / that's why / I mean
heard as  kulonikka, kulo nikka

conclusion   그러니까 내 말은...    so, what I'm saying is...   restarting your point
agreement    아 그니까~             right?? exactly              between friends
frustration  아 그러니까!           that's what I'm SAYING       sharp tone

breakdown 그러- + -니까     tone drawn-out = agree, sharp = frustration
see also 그래서, 그럼      short form 그니까 in casual speech
```

## Search

- One input, filters on every keystroke.
- Fields matched: `hangul`, `roman`, `heardAs`, `gloss`, `usages[].label`, `usages[].translation`, `usages[].example`. Not `notes` (too noisy).
- Normalize query and fields before comparing: lowercase, strip spaces, hyphens, apostrophes. "kulo nikka" and "kulonikka" must match the same entry.
- Matching order:
  1. Substring match on normalized `hangul`, `roman`, `heardAs`.
  2. Substring match on `gloss`, then usage labels/translations/examples.
  3. If steps 1–2 return nothing, fuzzy match: Damerau-Levenshtein distance ≤ 2 against each `roman` and `heardAs` value. Inline the function; no library.
- Rank results in that order, exact-field hits first. Within the same rank, keep group order.

## Visual direction

- This is a personal phrasebook, not a dashboard or a SaaS product. It should read like a well-set reference card.
- Hangul is the hero. Pick a Korean typeface deliberately (Pretendard, Noto Sans KR, or Nanum Gothic via webfont link) with system Korean fonts as fallback (Apple SD Gothic Neo, Malgun Gothic, Noto Sans CJK KR) so it still renders offline.
- One Latin body face, chosen to pair with the Korean face. Don't use a monospace face for labels.
- Hierarchy comes from size, weight, and contrast. Do not wrap every entry in an identical rounded card with a drop shadow. Separate entries with space and at most a hairline rule.
- Dark theme only. Tier 3 must stay readable (WCAG AA) on it.
- No decorative animation. The only motion is the highlight when a related link scrolls to an entry, and it respects `prefers-reduced-motion`.
- Responsive to phone width. On narrow screens the usage rows may stack (label above example/translation) but stay in the same order.
- Visible keyboard focus on the search input, chips, and links.
- Avoid these templated tells: ALL-CAPS labels; eyebrow labels above every heading; meta strings joined with middle dots; "→" appended to links; a warm cream background with terracotta accent; a near-black background with a single acid-green accent; the same border-radius and grey shadow on everything.

## Process

1. Read `words.md` in full. Convert every entry to `data.js`. Nothing dropped, nothing reworded.
2. Before writing CSS, write a short design plan: palette as 4–6 named hex values, the two typefaces and their roles, the entry layout as an ASCII wireframe. Check it against the "avoid" list above and revise anything that matches.
3. Build.
4. Open `index.html` from the filesystem (or screenshot it if your environment can) and run the checklist.

## Checklist

- [ ] Opens from `file://` with all entries rendered
- [ ] Typing `kulonikka` ranks 그러니까 first; `kudayso` → 그래서; `hak si dee` → 확실히; `kuelyum` → 그럼
- [ ] Typing `exactly` returns 맞아 and 그러니까
- [ ] Typing `그럼` returns 그럼 and 그러면
- [ ] Typing `bekjae` returns 배째라 with the best-guess marker visible
- [ ] Clicking a related link scrolls to the entry and highlights it
- [ ] Group chips filter the list and the counts update
- [ ] All three tiers visible with no interaction; tier 3 is visibly dimmer and still readable
- [ ] Usable at 380px width
- [ ] `README.md` explains how to add a word
- [ ] Every entry in `words.md` exists in `data.js` with identical wording
