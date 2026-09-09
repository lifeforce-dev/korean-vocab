import { normalize, rankEntries } from "./search.js";

const state = {
  groupId: null,
  query: "",
};

let currentView = null;
const highlightTimers = new Map();

function requireElement(root, selector) {
  const element = root.querySelector(selector);
  if (!(element instanceof HTMLElement)) {
    throw new Error(`Phrasebook is missing ${selector}`);
  }
  return element;
}

function readSnapshot(root) {
  const script = requireElement(root, "#_reader-phrasebook-snapshot");
  const snapshot = JSON.parse(script.textContent ?? "");
  if (!Array.isArray(snapshot.groups) || !Array.isArray(snapshot.entries)) {
    throw new Error("Phrasebook snapshot has an invalid shape");
  }
  return snapshot;
}

function buildView(root) {
  const snapshot = readSnapshot(root);
  const articleById = new Map(
    [...root.querySelectorAll("article[data-entry-id]")].map((article) => [
      article.dataset.entryId,
      article,
    ]),
  );
  const sectionByGroup = new Map(
    [...root.querySelectorAll("section[data-group]")].map((section) => [
      section.dataset.group,
      section,
    ]),
  );
  for (const entry of snapshot.entries) {
    if (!articleById.has(entry.id)) {
      throw new Error(`Phrasebook is missing article ${entry.id}`);
    }
  }
  for (const group of snapshot.groups) {
    if (!sectionByGroup.has(group.id)) {
      throw new Error(`Phrasebook is missing group ${group.id}`);
    }
  }
  return {
    articleById,
    list: requireElement(root, "#_reader-phrasebook-list"),
    root,
    search: requireElement(root, "#_reader-search"),
    sectionByGroup,
    snapshot,
  };
}

function updateChipCounts(view) {
  const counts = new Map(view.snapshot.groups.map((group) => [group.id, 0]));
  for (const { entry } of rankEntries(
    state.query,
    view.snapshot.entries,
    view.snapshot.groups,
    null,
  )) {
    counts.set(entry.group, (counts.get(entry.group) ?? 0) + 1);
  }
  for (const chip of view.root.querySelectorAll(".chip[data-group]")) {
    chip.setAttribute("aria-pressed", String(chip.dataset.group === state.groupId));
    const count = requireElement(chip, ".chip-count");
    count.textContent = String(counts.get(chip.dataset.group) ?? 0);
  }
}

function renderGrouped(view, matches) {
  const matchIds = new Set(matches.map(({ entry }) => entry.id));
  const visibleSections = [];
  for (const group of view.snapshot.groups) {
    const section = view.sectionByGroup.get(group.id);
    const groupEntries = view.snapshot.entries.filter(
      (entry) => entry.group === group.id && matchIds.has(entry.id),
    );
    if (groupEntries.length === 0 || !(section instanceof HTMLElement)) {
      continue;
    }
    for (const entry of groupEntries) {
      section.append(view.articleById.get(entry.id));
    }
    requireElement(section, ".group-count").textContent = String(groupEntries.length);
    visibleSections.push(section);
  }
  view.list.replaceChildren(...visibleSections);
}

function renderRanked(view, matches) {
  if (matches.length === 0) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = `No match for '${state.query}'. Try a different spelling of how it sounded.`;
    view.list.replaceChildren(empty);
    return;
  }
  const results = document.createElement("ol");
  results.className = "results";
  for (const { entry } of matches) {
    const item = document.createElement("li");
    item.className = "result-item";
    item.append(view.articleById.get(entry.id));
    results.append(item);
  }
  view.list.replaceChildren(results);
}

function render() {
  if (currentView === null) {
    return;
  }
  currentView.search.value = state.query;
  updateChipCounts(currentView);
  const matches = rankEntries(
    state.query,
    currentView.snapshot.entries,
    currentView.snapshot.groups,
    state.groupId,
  );
  if (normalize(state.query) === "") {
    renderGrouped(currentView, matches);
  } else {
    renderRanked(currentView, matches);
  }
  measureBar();
}

function measureBar() {
  const bar = document.querySelector(".bar");
  if (bar instanceof HTMLElement) {
    document.documentElement.style.setProperty("--bar-height", `${bar.offsetHeight}px`);
  }
}

function prefersReducedMotion() {
  return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

function scrollToEntry(entryId) {
  const entry = currentView?.articleById.get(entryId);
  if (!(entry instanceof HTMLElement) || !entry.isConnected) {
    return;
  }
  entry.scrollIntoView({
    behavior: prefersReducedMotion() ? "auto" : "smooth",
    block: "start",
  });
  entry.classList.remove("is-highlighted");
  window.requestAnimationFrame(() => entry.classList.add("is-highlighted"));
  const previousTimer = highlightTimers.get(entryId);
  if (previousTimer !== undefined) {
    window.clearTimeout(previousTimer);
  }
  highlightTimers.set(entryId, window.setTimeout(() => {
    entry.classList.remove("is-highlighted");
    highlightTimers.delete(entryId);
  }, 2000));
}

function initializePhrasebook(shouldFollowHash) {
  const root = document.querySelector("#_reader-phrasebook");
  if (!(root instanceof HTMLElement)) {
    throw new Error("Phrasebook root is missing");
  }
  currentView = buildView(root);
  const groupIds = new Set(currentView.snapshot.groups.map((group) => group.id));
  if (state.groupId !== null && !groupIds.has(state.groupId)) {
    state.groupId = null;
  }
  render();
  if (shouldFollowHash && window.location.hash.length > 1) {
    scrollToEntry(decodeURIComponent(window.location.hash.slice(1)));
  }
}

function isEditableTarget(target) {
  return target instanceof HTMLElement
    && (target.matches("input, textarea") || target.isContentEditable);
}

function showRefreshFailure() {
  const status = document.querySelector("#_reader-refresh-status");
  if (status instanceof HTMLElement) {
    status.textContent = "Refresh failed. The current words are still available.";
  }
}

document.addEventListener("input", (event) => {
  if (event.target instanceof HTMLInputElement && event.target.id === "_reader-search") {
    state.query = event.target.value;
    render();
  }
});

document.addEventListener("click", (event) => {
  if (!(event.target instanceof Element) || currentView === null) {
    return;
  }
  const chip = event.target.closest(".chip[data-group]");
  if (chip instanceof HTMLButtonElement && currentView.root.contains(chip)) {
    state.groupId = state.groupId === chip.dataset.group ? null : chip.dataset.group;
    render();
    return;
  }
  const link = event.target.closest("a.entry-link");
  if (!(link instanceof HTMLAnchorElement) || !currentView.root.contains(link)) {
    return;
  }
  event.preventDefault();
  state.query = "";
  state.groupId = null;
  render();
  scrollToEntry(decodeURIComponent(link.hash.slice(1)));
});

document.addEventListener("keydown", (event) => {
  if (event.key === "/" && !isEditableTarget(event.target)) {
    event.preventDefault();
    currentView?.search.focus();
    return;
  }
  if (event.key === "Escape" && event.target === currentView?.search) {
    state.query = "";
    render();
    currentView.search.blur();
  }
});

document.addEventListener("animationend", (event) => {
  if (event.target instanceof HTMLElement && event.target.matches(".entry")) {
    event.target.classList.remove("is-highlighted");
  }
});

document.addEventListener("htmx:afterSwap", (event) => {
  if (event.target instanceof HTMLElement && event.target.id === "_reader-phrasebook") {
    initializePhrasebook(false);
    currentView?.root.querySelector(".refresh-button")?.focus({ preventScroll: true });
  }
});

document.addEventListener("htmx:responseError", showRefreshFailure);
document.addEventListener("htmx:sendError", showRefreshFailure);
window.addEventListener("resize", measureBar);

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", () => initializePhrasebook(true), { once: true });
} else {
  initializePhrasebook(true);
}
