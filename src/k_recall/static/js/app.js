const resultSelector = "#_reader-phrasebook-list";
const sentinelSelector = "#_reader-more";
const sourceIntents = new WeakMap();
const requestIntents = new WeakMap();
// The generation of the intent that rendered each list root.
const rootGenerations = new WeakMap();
// A request that finishes sooner than this never shows the spinner.
const spinnerDelay = 50;
// The spinner keeps turning this long after a reply, so a request that starts
// inside the window keeps it up instead of blinking it off and on.
const spinnerLinger = 200;
let generation = 0;
let typingTimer;
let highlightTimer;
let spinnerShowTimer = 0;
let spinnerHideTimer = 0;
let isComposing = false;
let lastAddress = window.location.href;

const results = () => document.querySelector(resultSelector);
const search = () => document.querySelector("#_reader-search");
const controls = () => document.querySelector("#_reader-phrasebook");
const notifications = () => document.querySelector("#_reader-notifications");
const pendingIndicator = () => document.querySelector("#_reader-pending");

function showSpinner() {
  // setPending reads spinnerShowTimer to tell an armed delay from an expired one.
  spinnerShowTimer = 0;
  pendingIndicator()?.classList.add("is-pending");
}

function hideSpinner() {
  pendingIndicator()?.classList.remove("is-pending");
}

function setPending(isPending) {
  results()?.setAttribute("aria-busy", String(isPending));
  const indicator = pendingIndicator();
  if (!indicator) return;
  window.clearTimeout(spinnerHideTimer);
  if (isPending) {
    // Every keystroke calls this again. Neither a turning spinner nor an armed
    // spinnerShowTimer restarts, so typing cannot push the first turn back.
    if (indicator.classList.contains("is-pending") || spinnerShowTimer) return;
    spinnerShowTimer = window.setTimeout(showSpinner, spinnerDelay);
    return;
  }
  window.clearTimeout(spinnerShowTimer);
  spinnerShowTimer = 0;
  if (indicator.classList.contains("is-pending")) {
    spinnerHideTimer = window.setTimeout(hideSpinner, spinnerLinger);
  }
}

function beginIntent(historyMode = "push") {
  // Invalidate replies when intent changes, including before the typing delay.
  const intent = { generation: ++generation, historyMode, url: null };
  window.clearTimeout(typingTimer);
  window.clearTimeout(highlightTimer);
  results()?.querySelectorAll(".is-highlighted").forEach((entry) => entry.classList.remove("is-highlighted"));
  window.htmx.trigger(document.body, "htmx:abort");
  notifications()?.replaceChildren();
  setPending(true);
  measureBar();
  return intent;
}

function currentIntent(event) {
  const intent = requestIntents.get(event.detail.xhr);
  return intent?.generation === generation ? intent : null;
}

// A failed intent leaves the root it did not replace, so that root can append.
function restoreRootGeneration(intent) {
  const root = results();
  if (root) rootGenerations.set(root, intent.generation);
}

function showFailure(intent) {
  const alert = document.createElement("div");
  alert.className = "reader-error";
  alert.setAttribute("role", "alert");
  const message = document.createElement("p");
  message.textContent = "Request failed. The current phrases are still available. Retry or refresh words.";
  const retry = document.createElement("a");
  retry.href = intent.url;
  retry.dataset.readerRetry = "";
  if (intent.append) retry.dataset.readerAppend = "";
  retry.textContent = "Retry request";
  alert.append(message, retry);
  notifications().replaceChildren(alert);
  if (!intent.append) {
    restoreRootGeneration(intent);
    setPending(false);
  }
  measureBar();
}

function measureBar() {
  const bar = document.querySelector(".bar");
  document.documentElement.style.setProperty("--bar-height", `${bar?.offsetHeight ?? 0}px`);
}

function focusEntry(entryId, intentGeneration) {
  const entry = document.getElementById(entryId);
  if (!entry?.matches("article[data-entry-id]") || !results()?.contains(entry)) return;
  measureBar();
  entry.tabIndex = -1;
  entry.focus({ preventScroll: true });
  entry.scrollIntoView({
    behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth",
    block: "start",
  });
  entry.classList.add("is-highlighted");
  highlightTimer = window.setTimeout(() => {
    if (generation === intentGeneration) entry.classList.remove("is-highlighted");
  }, 2000);
}

function settleAppend(intent) {
  // HTMX fires htmx:afterSwap once per top-level node of the appended fragment.
  if (intent.settled) return;
  intent.settled = true;
  const root = results();
  const previous = intent.previousSection;
  const first = previous.nextElementSibling;
  const firstArticle = first?.querySelector("article[data-entry-id]") ?? null;
  if (first?.matches("section.group") && previous.matches("section.group")
      && first.dataset.group === previous.dataset.group) {
    const moved = first.querySelectorAll(":scope > article");
    previous.append(...moved);
    first.remove();
    // The merge moves these articles out before HTMX's settle task runs, so
    // that task walks a detached empty section and never processes them.
    for (const article of moved) window.htmx.process(article);
  }
  root.dataset.hasMore = root.querySelector(sentinelSelector) ? "true" : "false";
  if (intent.sentinelOwnedFocus && firstArticle) {
    firstArticle.tabIndex = -1;
    firstArticle.focus({ preventScroll: true });
    firstArticle.scrollIntoView({ behavior: "auto", block: "nearest" });
  }
}

// HTMX fires revealed for a sentinel that is in view while the swap's own XHR
// still occupies the body, hx-sync drops that request, and data-hx-revealed
// stops a second reveal, so the swap re-triggers it once the XHR is released.
function retrySpentReveal(root, rootGeneration) {
  if (rootGeneration !== generation || !root.isConnected) return;
  const link = root.querySelector(`${sentinelSelector} a`);
  if (!link?.hasAttribute("data-hx-revealed")) return;
  const rect = link.getBoundingClientRect();
  if (rect.top < window.innerHeight && rect.bottom >= 0) {
    window.htmx.trigger(link, "reader-more");
  }
}

function requestUrl(url, historyMode = "push") {
  const intent = beginIntent(historyMode);
  window.htmx.ajax("GET", url, {
    source: document.body,
    target: resultSelector,
    swap: "outerHTML swap:0 settle:0",
    event: new CustomEvent("reader-navigation", { detail: { readerIntent: intent } }),
  }).catch(() => {});
}

function scheduleSearch() {
  const intent = beginIntent("replace");
  typingTimer = window.setTimeout(() => {
    if (intent.generation === generation) {
      window.htmx.trigger(search().form, "reader-search", { readerIntent: intent });
    }
  }, 100);
}

function clearSearch() {
  search().value = "";
  window.htmx.trigger(search().form, "reader-search");
}

function updateControls(root) {
  const shell = controls();
  if (!shell) return;
  const isTarget = Boolean(root.dataset.targetId);
  const query = isTarget ? "" : root.dataset.query;
  const group = isTarget ? "" : root.dataset.group;
  const limit = root.dataset.limit ?? shell.querySelector('[name="limit"]').value;
  shell.dataset.revision = root.dataset.revision;
  // The input node stays mounted, so equal text retains its selection and caret.
  if (search().value !== query) search().value = query;
  for (const input of shell.querySelectorAll('input[type="hidden"]')) {
    if (input.name === "q") input.value = query;
    if (input.name === "group") input.value = group;
    if (input.name === "limit") input.value = limit;
  }
  const chips = document.querySelector("#_reader-chips");
  const focusedGroup = chips.contains(document.activeElement) ? document.activeElement.dataset.group : null;
  const metadata = root.querySelector("template[data-reader-groups]");
  if (metadata) chips.replaceChildren(metadata.content.cloneNode(true));
  for (const chip of chips.querySelectorAll("a[data-group]")) {
    const url = new URL(shell.dataset.readerUrl, window.location.origin);
    url.searchParams.set("page", "1");
    url.searchParams.set("limit", limit);
    if (query) url.searchParams.set("q", query);
    if (chip.dataset.group !== group) url.searchParams.set("group", chip.dataset.group);
    chip.href = url.pathname + url.search;
    chip.setAttribute("hx-get", chip.getAttribute("href"));
    if (chip.dataset.group === group) chip.setAttribute("aria-current", "page");
    else chip.removeAttribute("aria-current");
  }
  window.htmx.process(chips);
  if (focusedGroup) {
    [...chips.children].find((chip) => chip.dataset.group === focusedGroup)?.focus({ preventScroll: true });
  }
  const wordCount = root.querySelector("template[data-reader-word-count]");
  if (wordCount) document.querySelector("#_reader-word-count").replaceChildren(wordCount.content.cloneNode(true));
  measureBar();
}

function recordAddress(intent, root) {
  const url = new URL(intent.url);
  url.search = "";
  if (root.dataset.targetId) {
    url.hash = root.dataset.targetId;
  } else {
    url.hash = "";
    for (const [parameter, value] of Object.entries({
      q: root.dataset.query,
      group: root.dataset.group,
      page: root.dataset.page,
      limit: root.dataset.limit,
    })) {
      if (value) url.searchParams.set(parameter, value);
    }
  }
  const method = intent.historyMode === "push" ? "pushState" : "replaceState";
  window.history[method]({ reader: true }, "", url.pathname + url.search + url.hash);
  lastAddress = window.location.href;
}

function followAddress() {
  if (!results()) return;
  const url = new URL(window.location.href);
  if (url.hash.length > 1) {
    const entryUrl = (controls() ?? results()).dataset.entryUrl;
    let entryId;
    try {
      entryId = decodeURIComponent(url.hash.slice(1));
    } catch {
      entryId = url.hash.slice(1);
    }
    const target = new URL(entryUrl.replace("_id_", encodeURIComponent(entryId)), url.origin);
    target.searchParams.set("revision", results().dataset.revision);
    target.hash = url.hash;
    requestUrl(target.href, "replace");
  } else {
    url.searchParams.delete("revision");
    requestUrl(url.href, "replace");
  }
}

for (const eventName of ["click", "auxclick"]) {
  document.addEventListener(eventName, (event) => {
    if (!(event.target instanceof Element)) return;
    if (!event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey && event.button === 0) return;
    const link = event.target.closest(
      `a[href][hx-get][hx-target="${resultSelector}"], a[href][hx-get][hx-target="${sentinelSelector}"]`,
    );
    // HTMX cancels non-boosted anchor defaults before its confirmation event.
    if (link) event.stopPropagation();
  }, { capture: true });
}

document.addEventListener("htmx:confirm", (event) => {
  if (event.detail.target?.id === "_reader-more") {
    const root = results();
    const sentinel = event.detail.elt;
    if (isComposing || rootGenerations.get(root) !== generation || !root.contains(sentinel)) {
      event.preventDefault();
      return;
    }
    sourceIntents.set(sentinel, { generation, append: true, sentinel, url: null });
    return;
  }
  if (event.detail.target?.id !== "_reader-phrasebook-list") return;
  const source = event.detail.elt;
  if (isComposing && source === search()?.form) {
    event.preventDefault();
    return;
  }
  const preset = event.detail.triggeringEvent?.detail?.readerIntent;
  const intent = preset ?? beginIntent(source === search()?.form ? "replace" : "push");
  if (intent.generation !== generation) event.preventDefault();
  else {
    intent.paginationLink = source.matches(".pagination a") ? source : null;
    sourceIntents.set(source, intent);
  }
});

document.addEventListener("htmx:configRequest", (event) => {
  const config = event.detail;
  const intent = sourceIntents.get(config.elt);
  if (!intent) return;
  const url = new URL(config.path, window.location.href);
  if (config.elt.matches(".search-form, .refresh-form, .chip")) {
    url.searchParams.set("q", search().value);
    url.searchParams.set("page", "1");
    url.searchParams.delete("revision");
    if (!config.elt.matches(".chip")) {
      url.searchParams.set("group", results().dataset.group ?? "");
      url.searchParams.set("limit", controls().querySelector('[name="limit"]').value);
    }
    if (config.elt.matches(".refresh-form")) url.searchParams.set("refresh", "true");
  }
  intent.url = url.href;
  // HTMX's anchor scroll runs after swapping; entry focus owns the only scroll.
  url.hash = "";
  config.path = url.pathname + url.search;
  config.parameters = {};
});

document.addEventListener("htmx:beforeRequest", (event) => {
  const intent = sourceIntents.get(event.detail.elt);
  if (intent) requestIntents.set(event.detail.xhr, intent);
});

for (const eventName of ["htmx:beforeOnLoad", "htmx:beforeSwap"]) {
  document.addEventListener(eventName, (event) => {
    if (!requestIntents.has(event.detail.xhr)) return;
    const intent = currentIntent(event);
    if (!intent) {
      event.preventDefault();
      return;
    }
    if (eventName === "htmx:beforeSwap" && event.detail.isError) {
      const response = new DOMParser().parseFromString(event.detail.serverResponse, "text/html");
      if (!response.getElementById("_reader-error")) {
        event.preventDefault();
        showFailure(intent);
        return;
      }
      event.detail.shouldSwap = true;
      event.detail.target = notifications();
      event.detail.swapOverride = "innerHTML swap:0 settle:0";
    } else if (eventName === "htmx:beforeSwap" && event.detail.shouldSwap) {
      if (intent.append) {
        intent.sentinelOwnedFocus = document.activeElement === intent.sentinel;
        // The last section before #_reader-more, which the appended nodes follow.
        intent.previousSection = intent.sentinel.closest(sentinelSelector).previousElementSibling;
      } else intent.shouldFocusPage = intent.paginationLink === document.activeElement;
    }
  });
}

document.addEventListener("htmx:afterSwap", (event) => {
  const intent = currentIntent(event);
  if (!intent) return;
  if (event.detail.failed) {
    restoreRootGeneration(intent);
    measureBar();
    return;
  }
  if (intent.append) {
    settleAppend(intent);
    return;
  }
  if (event.target.id !== "_reader-phrasebook-list") return;
  const root = results();
  rootGenerations.set(root, intent.generation);
  window.setTimeout(() => retrySpentReveal(root, intent.generation), 0);
  updateControls(root);
  recordAddress(intent, root);
  if (root.dataset.targetId) focusEntry(root.dataset.targetId, intent.generation);
  else if (intent.shouldFocusPage) {
    const pageStatus = root.querySelector("#_reader-page-status");
    pageStatus.focus({ preventScroll: true });
    pageStatus.scrollIntoView({ behavior: "auto", block: "nearest" });
  }
});

document.addEventListener("htmx:afterRequest", (event) => {
  const intent = currentIntent(event);
  if (intent && !intent.append) setPending(false);
});

for (const eventName of ["htmx:sendError", "htmx:timeout"]) {
  document.addEventListener(eventName, (event) => {
    const intent = currentIntent(event);
    if (!intent) return;
    showFailure(intent);
  });
}

document.addEventListener("input", (event) => {
  if (event.target !== search()) return;
  if (isComposing || event.isComposing) return;
  scheduleSearch();
});
document.addEventListener("compositionstart", (event) => {
  if (event.target !== search()) return;
  isComposing = true;
  beginIntent("replace");
});
document.addEventListener("compositionend", (event) => {
  if (event.target !== search()) return;
  isComposing = false;
  scheduleSearch();
});
document.addEventListener("click", (event) => {
  if (!(event.target instanceof Element) || !results()) return;
  if (event.target.closest("[data-reader-clear]")) clearSearch();
  const retry = event.target.closest("[data-reader-retry]");
  if (retry && notifications().contains(retry) && !event.ctrlKey && !event.metaKey && event.button === 0) {
    event.preventDefault();
    if (retry.dataset.readerAppend !== undefined) {
      notifications().replaceChildren();
      const sentinel = results().querySelector(`${sentinelSelector} a`);
      if (sentinel) window.htmx.trigger(sentinel, "reader-more");
      return;
    }
    requestUrl(retry.href);
  }
});
document.addEventListener("keydown", (event) => {
  if (!search()) return;
  const isEditable = event.target instanceof HTMLElement
    && (event.target.matches("input, textarea, select") || event.target.isContentEditable);
  if (event.key === "/" && !isEditable && !event.ctrlKey && !event.metaKey && !event.altKey) {
    event.preventDefault();
    search().focus();
  }
  if (event.target === search() && !isComposing && !event.isComposing && event.key === "Escape") {
    event.preventDefault();
    clearSearch();
    search().blur();
  }
});

for (const eventName of ["popstate", "hashchange"]) {
  window.addEventListener(eventName, () => {
    if (lastAddress === window.location.href) return;
    lastAddress = window.location.href;
    followAddress();
  });
}
window.addEventListener("resize", measureBar);

function initialize() {
  controls()?.querySelector(".bar-inner").append(notifications());
  measureBar();
  if (!results()) return;
  window.history.replaceState({ reader: true }, "", window.location.href);
  rootGenerations.set(results(), generation);
  if (window.location.hash.length > 1) {
    if (results().dataset.targetId === window.location.hash.slice(1)) {
      focusEntry(results().dataset.targetId, generation);
    } else followAddress();
  }
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initialize, { once: true });
} else initialize();
