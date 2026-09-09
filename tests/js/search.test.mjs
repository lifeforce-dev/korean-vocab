import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import {
  damerauLevenshtein,
  normalize,
  rankEntries,
} from "../../src/k_recall/static/js/search.js";

const corpus = JSON.parse(await readFile(
  new URL("../../src/k_recall/seed.json", import.meta.url), "utf8",
));
const groups = [
  { id: "earlier", name: "Earlier", description: "First group" },
  { id: "later", name: "Later", description: "Second group" },
];

function createEntry(overrides = {}) {
  return {
    id: "entry",
    hangul: "가",
    roman: "unrelated",
    heardAs: ["unrelated"],
    gloss: "ordinary meaning",
    group: "later",
    usages: [{ label: "usual use", example: "문장", translation: "ordinary example" }],
    notes: {},
    added: "2026-09-08",
    ...overrides,
  };
}

function searchCorpus(query, groupId) {
  return rankEntries(query, corpus.entries, corpus.groups, groupId);
}

function resultIds(results) {
  return results.map(({ entry }) => entry.id);
}

test("a word found only in corpus notes produces no result", () => {
  assert.deepEqual(searchCorpus("kingdoms"), []);
});

test("notes, usage asides, and display metadata never become search fields", () => {
  const entry = createEntry({
    id: "hiddenidentifier",
    notes: {
      breakdown: "hiddenbreakdown",
      tone: "hiddentone",
      extra: "hiddenextra",
      related: ["hiddenrelated"],
      confusable: ["hiddenconfusable"],
    },
  });
  entry.usages[0].aside = "hiddenaside";
  const entries = [entry, createEntry({ id: "hiddenrelated" }),
    createEntry({ id: "hiddenconfusable" })];

  for (const query of ["hiddenidentifier", "hiddenbreakdown", "hiddentone",
    "hiddenextra", "hiddenrelated", "hiddenconfusable", "hiddenaside",
    "2026-09-08", "later", "Second group"]) {
    assert.deepEqual(rankEntries(query, entries, groups), [], query);
  }
});

test("unknown groups have no empty, direct, or fuzzy results", () => {
  for (const query of ["", "kulonikka", "kulonika"]) {
    assert.deepEqual(searchCorpus(query, "missing"), [], query);
  }
});

test("unrelated short corpus queries do not trigger fuzzy search", () => {
  assert.deepEqual(searchCorpus("xy"), []);
});

test("fuzzy search requires three normalized characters", () => {
  const entry = createEntry({ roman: "axz" });
  assert.deepEqual(rankEntries("x y", [entry], groups), []);
  assert.deepEqual(rankEntries("x y z", [entry], groups), [
    { entry, rank: 4, exact: false, distance: 2 },
  ]);
});

test("fuzzy search accepts distance two and rejects distance three", () => {
  const accepted = createEntry({ id: "accepted", roman: "abxy" });
  const rejected = createEntry({ id: "rejected", roman: "axyz" });
  assert.deepEqual(rankEntries("abcd", [rejected, accepted], groups), [
    { entry: accepted, rank: 4, exact: false, distance: 2 },
  ]);
});

test("fuzzy search excludes Hangul, meaning, and usage fields", () => {
  const entry = createEntry({
    hangul: "needle",
    gloss: "needle",
    usages: [{ label: "needle", example: "needle", translation: "needle" }],
  });
  assert.deepEqual(rankEntries("neadle", [entry], groups), []);
});

test("a substring corpus hit suppresses every fuzzy result", () => {
  assert.deepEqual(resultIds(searchCorpus("ani")), ["ani"]);
  assert.equal(searchCorpus("ani")[0].rank, 1);
});

test("even a usage substring suppresses an otherwise valid fuzzy result", () => {
  const fuzzy = createEntry({ id: "fuzzy", roman: "neadle" });
  const direct = createEntry({ id: "direct",
    usages: [{ label: "a needle", example: "문장", translation: "ordinary example" }],
  });
  assert.deepEqual(rankEntries("needle", [fuzzy, direct], groups), [
    { entry: direct, rank: 3, exact: false, distance: 0 },
  ]);
});

test("a direct match outside the filter does not suppress fuzzy matches inside", () => {
  const direct = createEntry({ id: "direct", group: "earlier", roman: "needle" });
  const fuzzy = createEntry({ id: "fuzzy", roman: "neadle" });
  const entries = [direct, fuzzy];
  assert.deepEqual(rankEntries("needle", entries, groups, "later"), [
    { entry: fuzzy, rank: 4, exact: false, distance: 1 },
  ]);
});

test("separators and case normalize together", () => {
  assert.equal(normalize("Kulo-Nikka's"), "kulonikkas");
  assert.equal(normalize(" \tKulo\nNikka\r\u00a0\u2019s-"), "kulonikkas");
});

test("normalization converts its input to a string", () => {
  for (const [input, expected] of [[123, "123"], [null, "null"],
    [undefined, "undefined"], [false, "false"], ["", ""]]) {
    assert.equal(normalize(input), expected);
  }
});

test("Hangul syllables decompose into compatibility jamo", () => {
  assert.equal(normalize("그럼"), "ㄱㅡㄹㅓㅁ");
});

test("a final consonant matches the next syllable's initial in a longer form", () => {
  assert.ok(normalize("그러면").startsWith(normalize("그럼")));
});

test("standalone compatibility jamo and non-separator punctuation pass through", () => {
  assert.equal(normalize("아ㅏㅏ!"), "ㅇㅏㅏㅏ!");
  assert.equal(normalize("ㄱㄲㄳㅏㅘㅢ!?/.,_\u2018\u2013\u{1f600}"),
    "ㄱㄲㄳㅏㅘㅢ!?/.,_\u2018\u2013\u{1f600}");
});

test("NFC composes modern jamo before compatibility decomposition", () => {
  assert.equal(normalize("\u1100\u1173\u1105\u1165\u11b7"), "ㄱㅡㄹㅓㅁ");
  assert.equal(normalize("E\u0301"), "\u00e9");
});

test("syllable bounds and all initial, medial, and final table indices are correct", () => {
  assert.equal(normalize("\uabff가힣\ud7a4"), "\uabffㄱㅏㅎㅣㅎ\ud7a4");
  assert.equal(normalize("가까나다따라마바빠사싸아자짜차카타파하"),
    "ㄱㅏㄲㅏㄴㅏㄷㅏㄸㅏㄹㅏㅁㅏㅂㅏㅃㅏㅅㅏㅆㅏㅇㅏㅈㅏㅉㅏㅊㅏㅋㅏㅌㅏㅍㅏㅎㅏ");
  assert.equal(normalize("가개갸걔거게겨계고과괘괴교구궈궤귀규그긔기"),
    "ㄱㅏㄱㅐㄱㅑㄱㅒㄱㅓㄱㅔㄱㅕㄱㅖㄱㅗㄱㅘㄱㅙㄱㅚㄱㅛㄱㅜㄱㅝㄱㅞㄱㅟㄱㅠㄱㅡㄱㅢㄱㅣ");
  const finals = ["", ..."ㄱㄲㄳㄴㄵㄶㄷㄹㄺㄻㄼㄽㄾㄿㅀㅁㅂㅄㅅㅆㅇㅈㅊㅋㅌㅍㅎ"];
  for (const [index, final] of finals.entries()) {
    assert.equal(normalize(String.fromCodePoint(0xac00 + index)), `ㄱㅏ${final}`);
  }
});

test("distance counts insertions, deletions, substitutions, and adjacent swaps", () => {
  for (const [source, target, expected] of [
    ["kulonikka", "kulonikka", 0],
    ["kulonika", "kulonikka", 1],
    ["kuolnikka", "kulonikka", 1],
    ["abc", "axc", 1],
    ["abc", "", 3],
    ["", "", 0],
    ["ab", "ba", 1],
  ]) {
    assert.equal(damerauLevenshtein(source, target), expected, `${source} to ${target}`);
    assert.equal(damerauLevenshtein(target, source), expected, `${target} to ${source}`);
  }
});

test("optimal string alignment cannot edit a transposed substring twice", () => {
  assert.equal(damerauLevenshtein("ca", "abc"), 3);
  assert.equal(damerauLevenshtein("abc", "ca"), 3);
  assert.deepEqual(rankEntries("abc", [createEntry({ roman: "ca" })], groups), []);
});

for (const [query, id] of [["kulonikka", "geureonikka"],
  ["kudayso", "geuraeseo"], ["hak si dee", "hwaksilhi"], ["kuelyum", "geureom"]]) {
  test(`the heard spelling ${query} ranks ${id} first`, () => {
    const results = searchCorpus(query);
    assert.ok(results.length > 0);
    assert.equal(results[0].entry.id, id);
    assert.equal(results[0].rank, 1);
    assert.equal(results[0].exact, true);
    assert.equal(results[0].distance, 0);
  });
}

test("exactly finds the gloss before the agreement example", () => {
  const results = searchCorpus("exactly");
  assert.deepEqual(resultIds(results), ["maja", "geureonikka"]);
  assert.deepEqual(results.map(({ rank }) => rank), [2, 3]);
});

for (const query of ["그럼", "geureom", "ㄱㅡㄹㅓㅁ"]) {
  test(`the query ${JSON.stringify(query)} ranks the short form before its extension`, () => {
    const results = searchCorpus(query);
    assert.deepEqual(resultIds(results), ["geureom", "geureomyeon"]);
    assert.deepEqual(results.map(({ rank, exact, distance }) => ({ rank, exact, distance })), [
      { rank: 1, exact: true, distance: 0 },
      { rank: 1, exact: false, distance: 0 },
    ]);
  });
}

test("the best guess for bekjae retains its unconfirmed marker", () => {
  const results = searchCorpus("bekjae");
  assert.ok(results.length > 0);
  assert.equal(results[0].entry.id, "baejjae");
  assert.equal(results[0].entry.unconfirmed, true);
});

test("a missing letter in kulonika finds geureonikka by fuzzy fallback", () => {
  const results = searchCorpus("kulonika");
  assert.deepEqual(resultIds(results), ["geureonikka"]);
  assert.equal(results[0].rank, 4);
  assert.equal(results[0].exact, false);
  assert.equal(results[0].distance, 1);
});

test("empty queries return all eighteen entries or the four selected connectors", () => {
  assert.deepEqual(searchCorpus(""), corpus.entries.map((entry) => (
    { entry, rank: 0, exact: false, distance: 0 }
  )));
  assert.equal(searchCorpus("").length, 18);
  assert.deepEqual(resultIds(searchCorpus("", "connectors")),
    ["geureonikka", "geuraeseo", "geureom", "geureomyeon"]);
});

test("meaning queries combine with the selected group", () => {
  assert.deepEqual(resultIds(searchCorpus("exactly", "reactions")), ["maja"]);
});

test("so returns each corpus entry once even when several fields match", () => {
  const ids = resultIds(searchCorpus("so"));
  assert.ok(ids.includes("geureonikka"));
  assert.ok(ids.includes("geuraeseo"));
  assert.equal(new Set(ids).size, ids.length);
});

for (const query of ["", "needle", "neadle"]) {
  test(`group and entry order break ties for query ${JSON.stringify(query)}`, () => {
    const entries = [
      createEntry({ id: "later-first", roman: "needle" }),
      createEntry({ id: "earlier-first", group: "earlier", roman: "needle" }),
      createEntry({ id: "later-second", roman: "needle" }),
      createEntry({ id: "earlier-second", group: "earlier", roman: "needle" }),
    ];
    assert.deepEqual(resultIds(rankEntries(query, entries, groups)),
      ["earlier-first", "earlier-second", "later-first", "later-second"]);
    assert.deepEqual(resultIds(rankEntries(query, entries, groups.toReversed())),
      ["later-first", "later-second", "earlier-first", "earlier-second"]);
    assert.deepEqual(resultIds(rankEntries(query, entries, groups, "earlier")),
      ["earlier-first", "earlier-second"]);
  });
}

test("omitted, null, and empty filters all leave the complete corpus available", () => {
  for (const query of ["", "exactly", "kulonika"]) {
    const expected = searchCorpus(query);
    assert.deepEqual(searchCorpus(query, null), expected);
    assert.deepEqual(searchCorpus(query, ""), expected);
  }
  assert.deepEqual(searchCorpus(" \t-'\u2019"), searchCorpus(""));
});

test("rank precedes exactness and exactness precedes group and input order", () => {
  const entries = [
    createEntry({ id: "usage-substring", group: "earlier",
      usages: [{ label: "a needle", example: "문장", translation: "ordinary example" }] }),
    createEntry({ id: "usage-exact",
      usages: [{ label: "needle", example: "문장", translation: "ordinary example" }] }),
    createEntry({ id: "gloss-substring", group: "earlier", gloss: "a needle" }),
    createEntry({ id: "gloss-exact", gloss: "needle" }),
    createEntry({ id: "sound-substring", group: "earlier", roman: "a needle" }),
    createEntry({ id: "sound-exact", roman: "needle" }),
  ];
  const results = rankEntries("needle", entries, groups);
  assert.deepEqual(resultIds(results), ["sound-exact", "sound-substring", "gloss-exact",
    "gloss-substring", "usage-exact", "usage-substring"]);
  assert.deepEqual(results.map(({ rank, exact, distance }) => [rank, exact, distance]),
    [[1, true, 0], [1, false, 0], [2, true, 0], [2, false, 0], [3, true, 0], [3, false, 0]]);
});

for (const [field, rank] of [["hangul", 1], ["roman", 1], ["heardAs", 1],
  ["gloss", 2], ["label", 3], ["translation", 3], ["example", 3]]) {
  test(`${field} uses normalized matches at rank ${rank}`, () => {
    const entry = createEntry();
    if (["label", "translation", "example"].includes(field)) {
      entry.usages.push({ ...entry.usages[0], [field]: "NEE-DLE'\u2019" });
    } else {
      entry[field] = field === "heardAs" ? ["a needle", "NEE-DLE'\u2019"] : "NEE-DLE'\u2019";
    }
    assert.deepEqual(rankEntries("NE EDLE", [entry], groups), [
      { entry, rank, exact: true, distance: 0 },
    ]);
  });
}

test("multiple field matches keep one result with exactness from its best rank", () => {
  const entry = createEntry({
    roman: "a needle",
    heardAs: ["another needle", "needle"],
    gloss: "needle",
    usages: [{ label: "needle", example: "needle", translation: "needle" }],
  });
  assert.deepEqual(rankEntries("needle", [entry], groups), [
    { entry, rank: 1, exact: true, distance: 0 },
  ]);
  const substring = { ...entry, heardAs: ["another needle"] };
  assert.deepEqual(rankEntries("needle", [substring], groups), [
    { entry: substring, rank: 1, exact: false, distance: 0 },
  ]);
});

test("minimum roman or heardAs distance precedes group order", () => {
  const farther = createEntry({ id: "farther", group: "earlier", roman: "abxy" });
  const roman = createEntry({ id: "roman", roman: "abdc" });
  const heard = createEntry({ id: "heard", heardAs: ["unrelated", "a-b'cE"] });
  assert.deepEqual(rankEntries("A BCD", [farther, roman, heard], groups), [
    { entry: roman, rank: 4, exact: false, distance: 1 },
    { entry: heard, rank: 4, exact: false, distance: 1 },
    { entry: farther, rank: 4, exact: false, distance: 2 },
  ]);
});

test("every search path preserves inputs and returns the original entry objects", () => {
  const input = structuredClone(corpus);
  input.entries.reverse();
  const before = structuredClone(input);

  for (const query of ["", "so", "geureom", "kulonika", "kingdoms"]) {
    const results = rankEntries(query, input.entries, input.groups);
    for (const result of results) {
      assert.equal(result.entry, input.entries.find((entry) => entry.id === result.entry.id));
      assert.deepEqual(Object.keys(result).sort(), ["distance", "entry", "exact", "rank"]);
    }
    assert.deepEqual(input, before, query);
  }
});

const parity = JSON.parse(await readFile(
  new URL("../fixtures/search-parity.json", import.meta.url), "utf8",
));

test("frozen seed and full ordered results preserve the search contract", () => {
  assert.deepEqual(parity.corpora.seed, corpus);
  for (const item of parity.searches) {
    const input = structuredClone(parity.corpora[item.corpus]);
    const before = structuredClone(input);
    const actual = rankEntries(item.query, input.entries, input.groups, item.group_id)
      .map(({ entry, rank, exact, distance }) => ({ id: entry.id, rank, exact, distance }));
    assert.deepEqual(actual, item.results, item.name);
    assert.deepEqual(input, before, item.name);
  }
});

test("frozen Unicode normalization and UTF-16 lengths match", () => {
  for (const item of parity.normalization) {
    const actual = normalize(item.text);
    assert.equal(actual, item.normalized, item.name);
    assert.equal(actual.length, item.utf16_length, item.name);
  }
});

test("all Hangul syllables and modern jamo use the complete compatibility tables", () => {
  const initials = [
    0x3131, 0x3132, 0x3134, 0x3137, 0x3138, 0x3139, 0x3141, 0x3142, 0x3143,
    0x3145, 0x3146, 0x3147, 0x3148, 0x3149, 0x314a, 0x314b, 0x314c, 0x314d, 0x314e,
  ];
  const finals = [
    0, 0x3131, 0x3132, 0x3133, 0x3134, 0x3135, 0x3136, 0x3137, 0x3139, 0x313a,
    0x313b, 0x313c, 0x313d, 0x313e, 0x313f, 0x3140, 0x3141, 0x3142, 0x3144,
    0x3145, 0x3146, 0x3147, 0x3148, 0x314a, 0x314b, 0x314c, 0x314d, 0x314e,
  ];
  for (let initial = 0; initial < initials.length; initial += 1) {
    for (let medial = 0; medial < 21; medial += 1) {
      for (let final = 0; final < finals.length; final += 1) {
        const syllable = String.fromCodePoint(0xac00 + initial * 588 + medial * 28 + final);
        const expected = String.fromCodePoint(initials[initial], 0x314f + medial)
          + (final === 0 ? "" : String.fromCodePoint(finals[final]));
        assert.equal(normalize(syllable), expected);
        assert.equal(normalize(syllable.normalize("NFD")), expected);
      }
    }
  }
});

test("frozen OSA values include UTF-16 units and exhaustive short strings", () => {
  for (const item of parity.osa) {
    assert.equal(damerauLevenshtein(item.source, item.target), item.distance);
  }
  for (const [row, source] of parity.osa_sequences.entries()) {
    for (const [column, target] of parity.osa_sequences.entries()) {
      assert.equal(damerauLevenshtein(source, target), parity.osa_distances[row][column],
        JSON.stringify([source, target]));
    }
  }
});
