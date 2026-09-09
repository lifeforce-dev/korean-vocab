const SYLLABLE_BASE = 0xac00;
const SYLLABLE_END = 0xd7a3;
const PER_INITIAL = 588;
const PER_MEDIAL = 28;
const INITIALS = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ";
const MEDIALS = "ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ";
const FINALS = ["", ..."ㄱㄲㄳㄴㄵㄶㄷㄹㄺㄻㄼㄽㄾㄿㅀㅁㅂㅄㅅㅆㅇㅈㅊㅋㅌㅍㅎ"];

/**
 * Normalize spelling and decompose Hangul into compatibility jamo.
 * @param {*} text Value to convert to a string before normalization.
 * @returns {string} Lowercase text without whitespace, hyphens, or apostrophes.
 */
export function normalize(text) {
  const normalized = String(text).normalize("NFC").toLowerCase().replace(/[\s'\u2019-]/g, "");
  return [...normalized].map((character) => {
    const code = character.codePointAt(0);
    if (code < SYLLABLE_BASE || code > SYLLABLE_END) {
      return character;
    }
    const index = code - SYLLABLE_BASE;
    const initial = Math.floor(index / PER_INITIAL);
    const medial = Math.floor((index % PER_INITIAL) / PER_MEDIAL);
    const final = index % PER_MEDIAL;
    return INITIALS[initial] + MEDIALS[medial] + FINALS[final];
  }).join("");
}

/**
 * Return optimal string alignment distance, including adjacent transpositions.
 * @param {string} source First string, already normalized if required by the caller.
 * @param {string} target Second string, already normalized if required by the caller.
 * @returns {number} Minimum count of unit-cost edits under optimal string alignment.
 */
export function damerauLevenshtein(source, target) {
  if (source === target) {
    return 0;
  }
  if (source.length === 0) {
    return target.length;
  }
  if (target.length === 0) {
    return source.length;
  }

  const distances = Array.from({ length: source.length + 1 }, (_, i) => (
    Array.from({ length: target.length + 1 }, (_, j) => (i === 0 ? j : j === 0 ? i : 0))
  ));
  for (let i = 1; i <= source.length; i += 1) {
    for (let j = 1; j <= target.length; j += 1) {
      const substitutionCost = source[i - 1] === target[j - 1] ? 0 : 1;
      distances[i][j] = Math.min(
        distances[i - 1][j] + 1,
        distances[i][j - 1] + 1,
        distances[i - 1][j - 1] + substitutionCost,
      );
      if (i > 1 && j > 1 && source[i - 1] === target[j - 2]
        && source[i - 2] === target[j - 1]) {
        distances[i][j] = Math.min(distances[i][j], distances[i - 2][j - 2] + 1);
      }
    }
  }
  return distances[source.length][target.length];
}

/**
 * @typedef {Object} SearchEntry
 * @property {string} hangul Korean spelling.
 * @property {string} roman Romanization.
 * @property {string[]} heardAs Heard spellings.
 * @property {string} gloss Meaning.
 * @property {string} group Group identifier.
 * @property {Array<{label: string, translation: string, example: string}>} usages Examples.
 */

/**
 * Rank a validated corpus by spelling, meaning, usage, then fuzzy spelling fallback.
 * @template {SearchEntry} Entry
 * @param {*} query Search text, normalized before matching.
 * @param {Entry[]} entries Corpus entries in their original order.
 * @param {Array<{id: string}>} groups Corpus groups in display order.
 * @param {string|null} [groupId] Selected group; omitted, null, or empty means all groups.
 * @returns {Array<{entry: Entry, rank: number, exact: boolean, distance: number}>} Matches.
 */
export function rankEntries(query, entries, groups, groupId) {
  const hasGroupFilter = groupId !== undefined && groupId !== null && groupId !== "";
  const candidates = entries.filter((entry) => !hasGroupFilter || entry.group === groupId);
  const normalizedQuery = normalize(query);
  const groupOrder = new Map(groups.map((group, index) => [group.id, index]));
  const entryOrder = new Map(entries.map((entry, index) => [entry, index]));

  function compareResults(left, right) {
    return left.rank - right.rank
      || Number(right.exact) - Number(left.exact)
      || left.distance - right.distance
      || groupOrder.get(left.entry.group) - groupOrder.get(right.entry.group)
      || entryOrder.get(left.entry) - entryOrder.get(right.entry);
  }

  if (normalizedQuery === "") {
    return candidates.map((entry) => ({ entry, rank: 0, exact: false, distance: 0 }))
      .sort(compareResults);
  }

  const matches = candidates.map((entry) => findEntryMatch(entry, normalizedQuery))
    .filter((match) => match !== null);
  if (matches.length > 0) {
    return matches.sort(compareResults);
  }
  if (normalizedQuery.length < 3) {
    return [];
  }

  return candidates.map((entry) => {
    const distance = Math.min(...[entry.roman, ...entry.heardAs].map((field) => (
      damerauLevenshtein(normalizedQuery, normalize(field))
    )));
    return { entry, rank: 4, exact: false, distance };
  }).filter(({ distance }) => distance <= 2).sort(compareResults);
}

function findEntryMatch(entry, query) {
  const fieldsByRank = [
    [entry.hangul, entry.roman, ...entry.heardAs],
    [entry.gloss],
    entry.usages.flatMap((usage) => [usage.label, usage.translation, usage.example]),
  ];
  for (const [index, fields] of fieldsByRank.entries()) {
    const normalizedFields = fields.map(normalize);
    if (normalizedFields.some((field) => field.includes(query))) {
      return {
        entry,
        rank: index + 1,
        exact: normalizedFields.includes(query),
        distance: 0,
      };
    }
  }
  return null;
}
