/**
 * @typedef {Object} Group
 * @property {string} id Slug that every Entry.group value refers to.
 * @property {string} name Display name of the group.
 * @property {string} description One line saying what the group covers.
 */

/**
 * @typedef {Object} Usage
 * @property {string} label One or two words naming the use.
 * @property {string} example Korean example, written in Hangul.
 * @property {string} translation English translation of the example; *text* marks emphasis.
 * @property {string} [aside] One clause of context for the example.
 */

/**
 * @typedef {Object} Notes
 * @property {string} [breakdown] How the word is built from its parts.
 * @property {string} [tone] How delivery changes what the word means.
 * @property {string[]} [related] Ids of entries with a related meaning.
 * @property {string[]} [confusable] Ids of entries that sound alike and mean something else.
 * @property {string} [extra] One or two sentences that fit none of the other keys.
 */

/**
 * @typedef {Object} Entry
 * @property {string} id Unique slug; the roman field, or its first form when roman has two.
 * @property {string} hangul Korean spelling; two forms are joined with a slash.
 * @property {string} roman Revised Romanization; two forms are joined with a slash.
 * @property {string[]} heardAs Spellings of how the word sounded, searched with the other fields.
 * @property {string} gloss Plain English meaning, six words or fewer.
 * @property {string} group Id of one Group in window.GROUPS.
 * @property {Usage[]} usages One object per distinct use of the word.
 * @property {Notes} notes Extra information; every key is optional.
 * @property {string} added Date the entry was added, as YYYY-MM-DD.
 * @property {boolean} [unconfirmed] Written only when the entry is a best guess for a heard sound.
 */

window.GROUPS = [
  { id: "connectors", name: "So / then", description: "Words that link one thought to the next. The 그- family.", },
  { id: "reactions", name: "Reactions", description: "What you say back: agreement, disbelief, \"and then?\"", },
  { id: "attention", name: "Getting attention", description: "Calling a server, stopping a stranger", },
  { id: "address", name: "Address", description: "What people call each other", },
  { id: "pronouns", name: "Pronouns", description: "I, that person, anyone", },
  { id: "adverbs", name: "Adverbs", description: "How, again, definitely, maybe", },
  { id: "slang", name: "Slang", description: "Attitude words", },
];

window.ENTRIES = [
  {
    id: "geureonikka",
    hangul: "그러니까",
    roman: "geureonikka",
    heardAs: ["kulonikka", "kulo nikka", "keulonikka", "kuronikka", "keunikka",],
    gloss: "so / that's why / I mean",
    group: "connectors",
    usages: [
      { label: "conclusion", example: "그러니까 내 말은...", translation: "so, what I'm saying is...", aside: "restarting or clarifying your point", },
      { label: "realization", example: "아 그러니까", translation: "ah, so that's why / oh, that's what you mean", },
      { label: "agreement", example: "아 그니까~", translation: "right?? exactly", aside: "very common between friends", },
      { label: "frustration", example: "아 그러니까!", translation: "ugh, that's what I'm *saying*!", aside: "sharp, when someone isn't getting it", },
    ],
    notes: {
      breakdown: "그러- (so / like that) + -니까 (because). Literally \"because it's like that.\"",
      tone: "drawn-out and friendly = agreement; short and sharp = frustration.",
      related: ["geuraeseo", "geureom", "geureomyeon",],
      extra: "그래서 = \"so (as a result)\"; 그러니까 = \"so (in other words / as I was saying)\". They overlap a lot. Casual speech shortens it to 그니까 (geunikka).",
    },
    added: "2026-09-07",
  },

  {
    id: "geuraeseo",
    hangul: "그래서",
    roman: "geuraeseo",
    heardAs: ["kudayso", "keudayso", "kuraeso",],
    gloss: "so / therefore / and then",
    group: "connectors",
    usages: [
      { label: "cause to result", example: "비가 와서... 그래서 안 갔어", translation: "it rained... so I didn't go", },
      { label: "moving a story along", example: "그래서 걔가 뭐랬어?", translation: "so, what did he say?", },
      { label: "prompting (rising)", example: "아 그래서??", translation: "oh, so...? and then?", aside: "nudging someone to keep telling the story", },
      { label: "dismissive (flat)", example: "그래서?", translation: "...and? so what?", aside: "same word, not impressed", },
    ],
    notes: {
      breakdown: "그래- (like that) + -서 (and so).",
      tone: "rising = engaged, \"what happened next?\"; flat = \"so what?\"",
      related: ["geureonikka", "geureom", "geureomyeon",],
      extra: "Standalone 그래서? is one of the most common ways to keep a conversation going.",
    },
    added: "2026-09-07",
  },

  {
    id: "geureom",
    hangul: "그럼",
    roman: "geureom",
    heardAs: ["kuelyum", "kurom", "keurum",],
    gloss: "then / in that case / of course",
    group: "connectors",
    usages: [
      { label: "transition", example: "그럼 갈까?", translation: "then, shall we go?", },
      { label: "agreement", example: "그럼! / 그럼요!", translation: "of course! / sure thing!", },
      { label: "sign-off", example: "그럼 안녕", translation: "well then, bye", },
    ],
    notes: {
      breakdown: "short form of 그러면.",
      tone: "as a standalone exclamation it's warm and emphatic — \"obviously yes.\"",
      related: ["geureomyeon", "geuraeseo", "geureonikka",],
      extra: "The ㄹ sounds between \"l\" and \"r,\" which is why it lands as \"kuelyum.\" Same family as 그래서 and 그러니까: all \"so / then\" connectors starting with 그-.",
    },
    added: "2026-09-08",
  },

  {
    id: "geureomyeon",
    hangul: "그러면",
    roman: "geureomyeon",
    heardAs: ["keulomyeon", "kuromyon", "kurumyeon",],
    gloss: "if so / then / in that case",
    group: "connectors",
    usages: [
      { label: "then what", example: "그러면 어떻게 해?", translation: "then what do we do?", },
      { label: "planning", example: "그러면 내일 보자", translation: "then let's meet tomorrow", },
    ],
    notes: {
      breakdown: "그러- (like that) + -면 (if). Literally \"if it's like that.\"",
      related: ["geureom",],
      extra: "Identical meaning to 그럼. People say 그럼 when moving fast and 그러면 when thinking or being a bit more deliberate or polite.",
    },
    added: "2026-09-08",
  },

  {
    id: "maja",
    hangul: "맞아",
    roman: "maja",
    heardAs: ["majja", "majja majja", "maja maja",],
    gloss: "right / that's right / exactly",
    group: "reactions",
    usages: [
      { label: "agreement", example: "맞아 맞아", translation: "yes yes, exactly", aside: "doubled for enthusiasm", },
      { label: "polite", example: "맞아요", translation: "that's right", aside: "to someone you're not casual with", },
      { label: "sudden recall", example: "맞다!", translation: "oh right!", aside: "when you just remembered something", },
    ],
    notes: {
      breakdown: "from 맞다 = \"to be correct / to fit.\"",
      tone: "맞아 맞아 is warm, nodding-along agreement.",
      related: ["geureonikka",],
      extra: "아 그니까 does the same job with more \"I know, right?\"",
    },
    added: "2026-09-08",
  },

  {
    id: "jinjja",
    hangul: "진짜 / 진짜로",
    roman: "jinjja / jinjjaro",
    heardAs: ["jinjja", "chinja", "jinjjaro", "ah jinjjaro",],
    gloss: "really / for real / seriously?",
    group: "reactions",
    usages: [
      { label: "question", example: "진짜?", translation: "really?", },
      { label: "disbelief (rising)", example: "아 진짜로??", translation: "wait, seriously??", },
      { label: "confirmation (flat)", example: "진짜로", translation: "yeah, for real", },
      { label: "intensifier", example: "진짜 맛있어", translation: "it's *really* good", },
      { label: "exasperation", example: "아 진짜...", translation: "ugh, seriously...", },
    ],
    notes: {
      breakdown: "진짜 = \"real / really\"; -로 = \"as / by way of,\" so 진짜로 = \"for real, genuinely.\"",
      tone: "rising = disbelief; flat = confirmation; trailing off = exasperation.",
      extra: "You'll hear plain 진짜 constantly. One of the highest-frequency words in casual speech.",
    },
    added: "2026-09-08",
  },

  {
    id: "ani",
    hangul: "아니",
    roman: "ani",
    heardAs: ["ani", "ahni",],
    gloss: "no / wait, no",
    group: "reactions",
    usages: [
      { label: "plain no", example: "아니", translation: "no", aside: "casual", },
      { label: "correcting", example: "아니, 이렇게!", translation: "no, like *this*!", aside: "fronting a correction", },
      { label: "not that", example: "아니, 그게 아니라", translation: "no, that's not it, it's...", },
    ],
    notes: {
      related: ["ireoke", "jagiya",],
      extra: "Polite form is 아니요 (aniyo). 아니야 (aniya) = \"it's not / that's not it\" as a full statement.",
    },
    added: "2026-09-07",
  },

  {
    id: "jeogiyo",
    hangul: "저기요",
    roman: "jeogiyo",
    heardAs: ["jogiyo", "chogiyo",],
    gloss: "excuse me",
    group: "attention",
    usages: [
      { label: "calling a server", example: "저기요!", translation: "excuse me!", aside: "raise a hand", },
      { label: "stopping a stranger", example: "저기요, 이거 떨어뜨리셨어요", translation: "excuse me, you dropped this", },
      { label: "hesitation filler", example: "저기...", translation: "um, so...", aside: "no 요, at the start of a sentence when you're working up to something", },
    ],
    notes: {
      breakdown: "저기 (over there) + -요 (polite). Literally \"over there, please.\"",
      related: ["yeogiyo",],
      confusable: ["jagiya",],
      extra: "저기요 starts with the vowel in \"sun\" (ㅓ); 자기야 with the vowel in \"father\" (ㅏ). Context saves you: a server hearing anything close will come over, and 자기야 has an affectionate sing-song that 저기요 never has.",
    },
    added: "2026-09-07",
  },

  {
    id: "yeogiyo",
    hangul: "여기요",
    roman: "yeogiyo",
    heardAs: ["yogiyo",],
    gloss: "over here! / excuse me",
    group: "attention",
    usages: [
      { label: "calling a server", example: "여기요!", translation: "over here!", aside: "same job as 저기요, slightly more \"at this table\"", },
      { label: "handing something over", example: "여기요", translation: "here you go", },
    ],
    notes: {
      breakdown: "여기 (here) + -요 (polite).",
      related: ["jeogiyo",],
      extra: "Interchangeable with 저기요 for getting a server. 여기 = here, 저기 = there.",
    },
    added: "2026-09-07",
  },

  {
    id: "jagiya",
    hangul: "자기야",
    roman: "jagiya",
    heardAs: ["jagiya", "chagiya",],
    gloss: "babe / honey",
    group: "address",
    usages: [
      { label: "calling your partner", example: "자기야, 이거 봐", translation: "babe, look at this", },
      { label: "correcting, playfully", example: "아니 자기야, 이렇게!", translation: "no babe, like *this*!", },
      { label: "exasperated", example: "아ㅏㅏ 이렇게 자기야", translation: "ahhh, like this, babe!", aside: "drawn-out 아 while showing them how", },
    ],
    notes: {
      breakdown: "자기 (self / oneself, repurposed as \"you, my person\") + -야 (vocative, calling someone).",
      tone: "affectionate, often sing-song.",
      confusable: ["jeogiyo",],
      extra: "Couple-only. Partners use it; friends don't. It's \"babe,\" not \"dude.\"",
    },
    added: "2026-09-07",
  },

  {
    id: "jega",
    hangul: "제가",
    roman: "jega",
    heardAs: ["chaega", "jaega",],
    gloss: "I (polite, as subject)",
    group: "pronouns",
    usages: [
      { label: "volunteering", example: "제가 할게요", translation: "I'll do it", },
      { label: "me?", example: "제가요?", translation: "me?", },
    ],
    notes: {
      breakdown: "저 (humble \"I\") + -가 (subject marker), contracted to 제가.",
      confusable: ["jyaega",],
      extra: "내가 (naega) is the casual version, with friends. 제가 is for strangers, elders, coworkers. Word-initial ㅈ sounds halfway between \"j\" and \"ch\" to English ears, hence \"chaega.\"",
    },
    added: "2026-09-07",
  },

  {
    id: "jyaega",
    hangul: "쟤가",
    roman: "jyaega",
    heardAs: ["chaega", "jyaega",],
    gloss: "that person over there (as subject)",
    group: "pronouns",
    usages: [
      { label: "pointing at someone", example: "쟤가 그랬어", translation: "that guy did it / that's who said it", },
    ],
    notes: {
      breakdown: "저 애 (that kid / that person) contracts to 쟤, + -가 (subject marker).",
      confusable: ["jega",],
      extra: "If someone's gesturing at a third person while saying it, it's 쟤가, not 제가. Slightly informal, mildly dismissive; you wouldn't use it about your boss.",
    },
    added: "2026-09-08",
  },

  {
    id: "amuna",
    hangul: "아무나",
    roman: "amuna",
    heardAs: ["ahmunah", "amuna",],
    gloss: "anyone / whoever",
    group: "pronouns",
    usages: [
      { label: "anyone can", example: "아무나 해도 돼", translation: "anyone can do it", },
      { label: "not just anyone", example: "아무나 만나지 마", translation: "don't date just anyone", },
    ],
    notes: {
      breakdown: "아무 (any) + -나 (or / whichever).",
      tone: "often slightly dismissive, \"whoever.\"",
      extra: "아무도 (amudo) = \"nobody,\" always with a negative verb. 아무거나 (amugeona) = \"anything / whatever,\" the classic answer to \"what do you want to eat.\" If what you heard came mid-sentence with a pause after, it may have been 아, 뭐냐 (a, mwonya) = \"ah, what was it...\", the filler people say while trying to remember a word or name.",
    },
    added: "2026-09-08",
  },

  {
    id: "ireoke",
    hangul: "이렇게",
    roman: "ireoke",
    heardAs: ["eelokay", "irokay", "iroke",],
    gloss: "like this / this way",
    group: "adverbs",
    usages: [
      { label: "demonstrating", example: "이렇게 하는 거야", translation: "this is how you do it", },
      { label: "correcting", example: "아니, 이렇게!", translation: "no, like *this*!", },
      { label: "exasperated", example: "아ㅏㅏ 이렇게", translation: "ahhh, like this!", aside: "mild exasperation while showing someone how", },
    ],
    notes: {
      breakdown: "이렇- (this way, from 이러하다) + -게 (adverb ending).",
      related: ["ani", "jagiya",],
      extra: "Usually said while gesturing. Same 이/그/저 pattern as 여기/저기: 그렇게 (geureoke) = \"like that,\" 저렇게 (jeoreoke) = \"like that over there.\"",
    },
    added: "2026-09-07",
  },

  {
    id: "dasi",
    hangul: "다시",
    roman: "dasi",
    heardAs: ["dashi", "tashi",],
    gloss: "again",
    group: "adverbs",
    usages: [
      { label: "do-over", example: "다시 해", translation: "do it again", },
      { label: "one more time", example: "다시 한번", translation: "one more time", },
      { label: "repeat that", example: "다시 말해줘", translation: "say it again", },
      { label: "never again", example: "다시는 안 해", translation: "I'm never doing that again", aside: "다시는 + negative verb", },
    ],
    notes: {
      tone: "neutral. 다시는 with a negative is emphatic.",
    },
    added: "2026-09-08",
  },

  {
    id: "hwaksilhi",
    hangul: "확실히",
    roman: "hwaksilhi",
    heardAs: ["hak si dee", "hakshiri", "hwakshiri",],
    gloss: "definitely / for sure / clearly",
    group: "adverbs",
    usages: [
      { label: "certainty", example: "확실히 맛있어", translation: "it's definitely good", },
      { label: "noticeable difference", example: "확실히 달라", translation: "it's clearly different", },
    ],
    notes: {
      breakdown: "확실 (certain) + -히 (adverb ending).",
      confusable: ["hoksi",],
      extra: "The -히 ending is pronounced like a flapped \"ri,\" which is why it lands as \"dee.\"",
    },
    added: "2026-09-08",
  },

  {
    id: "hoksi",
    hangul: "혹시",
    roman: "hoksi",
    heardAs: ["hokshi", "hak si",],
    gloss: "by any chance / maybe",
    group: "adverbs",
    usages: [
      { label: "softening a question", example: "혹시 시간 있어요?", translation: "do you happen to have time?", },
      { label: "checking", example: "혹시 한국 사람이에요?", translation: "are you Korean, by any chance?", },
    ],
    notes: {
      tone: "polite hedge. Opening a question to a stranger with 혹시 makes it much softer.",
      confusable: ["hwaksilhi",],
      extra: "Two syllables where 확실히 is three, and the opposite job: hedging instead of asserting. Super common opener when asking a stranger for something.",
    },
    added: "2026-09-08",
  },

  {
    id: "baejjae",
    hangul: "배째 / 배째라",
    roman: "baejjae / baejjaera",
    heardAs: ["bekjae", "bae jjae", "baejjae",],
    gloss: "sue me / do your worst / whatever",
    group: "slang",
    usages: [
      { label: "refusing", example: "나 못 해, 배째.", translation: "can't do it, sue me", },
      { label: "defiant attitude", example: "배째라 식으로 나왔어", translation: "he came at it with a 'do your worst' attitude", },
    ],
    notes: {
      breakdown: "배 (belly) + 째라 (cut it open). Literally \"cut my belly open,\" so \"go ahead, I don't care.\"",
      tone: "defiant, casual. Not for coworkers.",
      extra: "Best guess for what I heard as \"bekjae.\" Other candidates: 백제 (Baekje), one of Korea's ancient Three Kingdoms, heard in historical dramas and southwestern place names; 백지 (baekji) = \"blank paper,\" as in 머리가 백지가 됐어 = \"my mind went blank.\"",
    },
    added: "2026-09-08",
    unconfirmed: true,
  },
];
