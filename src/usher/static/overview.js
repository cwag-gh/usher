// The overview's rows, grouped and sorted in the page (see overview.html).
// Group by need (error, waiting on you, working, idle), by repo, by weight,
// or not at all; sort each group by need, by when its work started, by when
// it was last active, or by weight. The choice is kept in the browser.
//
// Rows are moved, never drawn again, so words being written in a row's box
// stay there, and the focus stays where it was. The 2-second poll swaps each
// row's status (_status.html), whose data-* attributes say what to group and
// sort by; the rows are put in order again after each poll, so a row moves to
// its group as its state changes, open or not. The order holds only while
// something is being written in a row or a row is dragged.
//
// Grouped by weight, a row's grip drags it onto another weight's group, or
// onto a place above the top weight or below the bottom one, to give it that
// weight: posted as the weight box under ⋯ posts it.
//
// The address #row-<name> names a row to show: where a link to a task in the
// usher agent's chat goes while no card of the task waits.
//
// While a focus block runs, the rows of other projects fold into one group at
// the foot, however the rest are grouped. Opening it is for this page only,
// and the hub counts it.
//
// Then, at the end, the usher agent's chat: where it is scrolled to.
(() => {
  const VIEW = "usher.overviewView";
  const aside = document.querySelector(".overview .tasks");
  const list = document.getElementById("row-list");
  const topPlace = aside.querySelector(".new-weight.top");
  restoreShare(aside.closest("[data-split]"));  // the bar between the columns (base.html)

  const GROUPS = ["none", "need", "repo", "weight"];
  const NEEDS = ["error", "waiting", "working", "idle"];
  const NEED_LABEL = { error: "Error", waiting: "Waiting on you", working: "Working", idle: "Idle" };
  // A sort with a direction says each way in words, and shows it as an arrow
  // on its button (↑: oldest or earliest first). Clicking it again turns it.
  const SORTS = {
    need: {},
    started: { down: "oldest first", up: "newest first", arrow: { down: "↑", up: "↓" } },
    active: { down: "latest first", up: "earliest first", arrow: { down: "↓", up: "↑" } },
    weight: {},
  };

  let view = { group: "need", sort: "started", dir: "down", folded: [] };
  try {
    view = { ...view, ...JSON.parse(localStorage.getItem(VIEW) || "{}") };
  } catch {}
  if (!GROUPS.includes(view.group)) view.group = "need";
  if (!(view.sort in SORTS)) view.sort = "started";
  if (view.dir !== "up") view.dir = "down";
  const save = () => localStorage.setItem(VIEW, JSON.stringify(view));

  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
  const num = (v) => (v === undefined || v === "" ? null : Number(v));
  function rowData(row) {
    const s = row.querySelector(".row-status").dataset;
    return {
      row,
      name: row.dataset.name,
      status: s.status,
      weight: Number(s.weight),
      repo: s.repo,
      repoOrder: Number(s.repoOrder),
      repoHue: s.repoHue,
      main: "main" in s,  // the repo's own session, not a task
      started: num(s.started),
      active: num(s.active),
      place: num(s.place),
      cards: Number(s.cards),
      oldest: num(s.oldest),
      oldestAgo: s.oldestAgo,
      outside: s.outside,  // until when a focus on another repo holds it
    };
  }

  // ---- Sorting and grouping ----
  // Each group keeps the sort's order; grouped by repo, the repo's own row
  // leads its group, its tasks' rows after it in the sort's order.
  // Where a row's first card is in the queue; rows with none after the rest.
  const byPlace = (a, b) => (a.place ?? 1e9) - (b.place ?? 1e9);
  // Highest weight first; a tie in the order its cards come up, then by name.
  const byWeight = (a, b) => b.weight - a.weight || byPlace(a, b) || a.name.localeCompare(b.name);
  const COMPARE = {
    need: (a, b) => NEEDS.indexOf(a.status) - NEEDS.indexOf(b.status) || byPlace(a, b),
    started: (a, b) => a.started - b.started,
    active: (a, b) => b.active - a.active,
    weight: byWeight,
  };
  const TIMES = { started: "started", active: "active" };
  function sorted(rows) {
    const compare = COMPARE[view.sort];
    const sign = SORTS[view.sort].down && view.dir === "up" ? -1 : 1;  // need and weight have one way
    const time = TIMES[view.sort];
    return [...rows].sort((a, b) => {
      if (time && (a[time] === null || b[time] === null)) {
        // A row with no such time goes last, whichever way.
        return (a[time] === null) - (b[time] === null) || byWeight(a, b);
      }
      return sign * compare(a, b) || byWeight(a, b);
    });
  }
  let heldShown = false;
  function groupsOf(rows) {
    const held = rows.filter((r) => r.outside);
    const groups = grouped(rows.filter((r) => !r.outside));
    if (!held.length) {
      heldShown = false;  // the next block starts folded
      return groups;
    }
    const label = `Other projects: held until ${held[0].outside}`;
    return [...groups, { key: "held", label, held: true, rows: sorted(held) }];
  }
  function grouped(rows) {
    const all = sorted(rows);
    if (view.group === "need") {
      return NEEDS.map((status) => ({
        key: status,
        label: NEED_LABEL[status],
        cls: status,
        rows: all.filter((r) => r.status === status),
      }));
    }
    if (view.group === "repo") {
      const order = new Map(all.map((r) => [r.repo, r.repoOrder]));
      const repos = [...order.keys()].sort((a, b) => order.get(a) - order.get(b));
      return repos.map((repo) => {
        const mine = all.filter((r) => r.repo === repo);
        mine.sort((a, b) => b.main - a.main);  // stable: the tasks keep the sort's order
        // The heading's swatch is the repo's colour, which each of its rows has.
        const hue = mine[0].repoHue || "";
        return { key: repo, label: repo, hue, rows: mine };
      });
    }
    if (view.group === "weight") {
      const weights = [...new Set(all.map((r) => r.weight))].sort((a, b) => b - a);
      return weights.map((w) => ({ key: String(w), label: `Weight ${w}`, weight: w, rows: all.filter((r) => r.weight === w) }));
    }
    return [{ key: "all", label: null, rows: all }];
  }
  const isFolded = (g) => g.held ? !heldShown : view.folded.includes(`${view.group}:${g.key}`);
  function heading(g) {
    const folded = isFolded(g);
    const count = (status) => g.rows.filter((r) => r.status === status).length;
    let pills = "";
    let sub = "";
    if (g.held) {
      sub = folded ? "show" : "hide";  // not what waits in it: that is what it holds back
    } else if (view.group === "need") {
      if (g.key === "waiting") {
        const cards = g.rows.reduce((n, r) => n + r.cards, 0);
        const first = g.rows.filter((r) => r.oldest !== null).sort((a, b) => a.oldest - b.oldest)[0];
        sub = `${cards} card${cards === 1 ? "" : "s"}${first ? `, the oldest ${first.oldestAgo}` : ""}`;
      }
    } else {
      // A folded group still says what in it needs you.
      const errors = count("error");
      if (errors) pills += `<span class="pill is-error">${errors} error${errors === 1 ? "" : "s"}</span>`;
      if (count("waiting")) pills += `<span class="pill is-waiting">${count("waiting")} waiting</span>`;
      sub = [count("working") && `${count("working")} working`, count("idle") && `${count("idle")} idle`]
        .filter(Boolean)
        .join(" · ");
    }
    const swatch = g.hue ? `<span class="swatch" style="--hue: ${esc(g.hue)}"></span>` : "";
    return (
      `<button type="button" class="group-head" data-fold="${esc(view.group)}:${esc(g.key)}" aria-expanded="${!folded}">` +
      `<span class="caret">${folded ? "▸" : "▾"}</span>` +
      `<span class="label${g.cls ? ` is-${g.cls}` : ""}">${swatch}${esc(g.label)}</span>` +
      `${g.held ? "" : `<span class="n">${g.rows.length}</span>`}${pills}<span class="sub">${esc(sub)}</span></button>`
    );
  }

  // ---- The bar over the rows ----
  function showView() {
    aside.dataset.group = view.group;
    aside.dataset.sort = view.sort;
    aside.dataset.dir = view.dir;
    for (const b of aside.querySelectorAll("#view-group button")) b.classList.toggle("on", b.dataset.group === view.group);
    for (const b of aside.querySelectorAll("#view-sort button")) {
      const on = b.dataset.sort === view.sort;
      const s = SORTS[b.dataset.sort];
      b.classList.toggle("on", on);
      const arrow = b.querySelector(".arrow");
      if (!arrow) continue;
      // Both sorts with a direction keep room for the arrow, so the bar never
      // changes width; only the one in use shows it.
      arrow.textContent = s.arrow[on ? view.dir : "down"];
      arrow.classList.toggle("shown", on);
      const other = view.dir === "up" ? "down" : "up";
      b.title = on ? `${s[view.dir]}; click for ${s[other]}` : s.down;
    }
  }

  // ---- Putting the rows in order ----
  // The groups and rows shown, in order, so a poll that changes neither moves
  // nothing; and each heading as drawn, so one that changed (how long the
  // oldest card has waited, say) is drawn again where it is. Moving the rows
  // would drop a selection in them and replay a row's mark of where it landed.
  let drawn = "";
  const heads = new Map();
  let dragged = null;
  // Held while a row is dragged, or while the cursor is in a row's box with
  // words in it (or images pasted with them), or in its weight box with a new
  // weight typed: moving it would take the cursor out, and a weight half typed
  // would be sent. Not while a row is only open, or a button or link in it has
  // the focus (⋯ keeps it once clicked): either can last for good, and the rows
  // would stop following their states.
  function held() {
    if (dragged) return true;
    const field = document.activeElement;
    if (!field || !field.matches("textarea, input") || !list.contains(field)) return false;
    const pasted = field.form && field.form.querySelector("input[name=images]");
    const typed = field.matches("textarea") ? field.value.trim() !== "" : field.value !== field.defaultValue;
    return typed || Boolean(pasted && pasted.files.length);
  }
  function dropPlace(weight, cls) {
    const place = cls === "top" ? topPlace : document.createElement("div");
    place.className = `new-weight ${cls}`;
    place.dataset.weight = weight;
    place.textContent = `drop here for weight ${weight}`;
    return place;
  }
  function regroup(force = false) {
    showView();
    if (!force && held()) return;
    const rows = [...list.querySelectorAll(".row")].map(rowData);
    const groups = groupsOf(rows).filter((g) => g.rows.length);
    const shape = JSON.stringify([view.group, groups.map((g) => [g.key, g.rows.map((r) => r.name)])]);
    if (shape === drawn) {
      for (const group of list.querySelectorAll(".group")) {
        const g = groups.find((found) => found.key === group.dataset.key);
        const head = g && heading(g);
        if (!head || heads.get(g.key) === head) continue;
        heads.set(g.key, head);
        group.classList.toggle("folded", isFolded(g));
        group.querySelector(".group-head").outerHTML = head;
      }
      return;
    }
    drawn = shape;
    heads.clear();
    const focused = document.activeElement;  // taken out with its row, so put back
    const parts = document.createDocumentFragment();
    for (const g of groups) {
      const box = document.createElement("div");
      box.className = "rows";
      for (const r of g.rows) box.appendChild(r.row);
      if (g.label === null) {
        parts.appendChild(box);
        continue;
      }
      const group = document.createElement("section");
      group.className = "group";
      group.classList.toggle("folded", isFolded(g));
      group.dataset.key = g.key;
      if (g.weight !== undefined) group.dataset.weight = g.weight;
      const head = heading(g);
      heads.set(g.key, head);
      group.innerHTML = head;
      group.appendChild(box);
      parts.appendChild(group);
    }
    // Grouped by weight, places for a weight no row has yet, shown while a
    // row is dragged: one over the bar above, one after the last group.
    delete topPlace.dataset.weight;
    const weights = groups.filter((g) => g.weight !== undefined).map((g) => g.weight);
    if (weights.length) {
      dropPlace(weights[0] + 1, "top");
      parts.appendChild(dropPlace(weights[weights.length - 1] - 1, "bottom"));
    }
    list.replaceChildren(parts);
    if (focused && focused !== document.activeElement && list.contains(focused)) focused.focus({ preventScroll: true });
  }
  const later = () => setTimeout(() => regroup(), 0);

  aside.querySelector(".view-bar").addEventListener("click", (event) => {
    const b = event.target.closest("button");
    if (!b) return;
    if (b.dataset.group) view.group = b.dataset.group;
    else if (b.dataset.sort === view.sort && SORTS[view.sort].down) view.dir = view.dir === "up" ? "down" : "up";
    else if (b.dataset.sort) {
      view.sort = b.dataset.sort;
      view.dir = "down";
    } else return;
    save();
    regroup(true);
  });
  list.addEventListener("click", (event) => {
    const head = event.target.closest(".group-head");
    if (!head) return;
    const key = head.dataset.fold;
    if (head.closest(".group").dataset.key === "held") {
      heldShown = !heldShown;
      if (heldShown) htmx.ajax("POST", "/focus/peek", { swap: "none" });
      regroup(true);
      return;
    }
    view.folded = view.folded.includes(key) ? view.folded.filter((k) => k !== key) : [...view.folded, key];
    save();
    regroup(true);
  });
  list.addEventListener("focusout", later);  // the cursor left a box being written in
  document.addEventListener("htmx:afterRequest", (event) => {
    if (event.detail.requestConfig.path.startsWith("/fragments/overview")) later();
  });

  // ---- Dragging a row to another weight ----
  // A weight's group, or a place for a new weight; not the row under the
  // pointer, whose status says its weight too but is drawn in the group's box.
  const ZONES = ".group[data-weight], .new-weight[data-weight]";
  const zoneOf = (event) => (dragged && event.target.closest ? event.target.closest(ZONES) : null);
  aside.addEventListener("dragstart", (event) => {
    const grip = event.target.closest && event.target.closest(".grip");
    if (!grip) return;
    if (view.group !== "weight") {
      event.preventDefault();
      return;
    }
    const row = grip.closest(".row");
    dragged = row;
    event.dataTransfer.setData("text/plain", row.dataset.name);
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setDragImage(row, 12, 12);
    // After the browser has its picture of the row: dim it, show the places.
    setTimeout(() => {
      aside.classList.add("dragging");
      row.classList.add("being-dragged");
    }, 0);
  });
  aside.addEventListener("dragover", (event) => {
    const zone = zoneOf(event);
    for (const z of aside.querySelectorAll(".drop-over")) if (z !== zone) z.classList.remove("drop-over");
    if (!zone) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    zone.classList.add("drop-over");
  });
  aside.addEventListener("drop", (event) => {
    const zone = zoneOf(event);
    if (!zone) return;
    event.preventDefault();
    const row = dragged;
    const weight = Number(zone.dataset.weight);
    const status = row.querySelector(".row-status");
    if (Number(status.dataset.weight) === weight) return;
    // Shown at once; the next poll brings the hub's word, and the queue's.
    // The weight box under ⋯ shows it too, as saved, not as being written:
    // a box being written in holds off the page's reload for a new row.
    status.dataset.weight = weight;
    const box = row.querySelector(".weight input");
    if (box) box.defaultValue = box.value = weight;
    row.classList.add("moved");
    setTimeout(() => row.classList.remove("moved"), 1700);
    htmx.ajax("POST", `/projects/${encodeURIComponent(row.dataset.name)}/weight`, { values: { weight }, swap: "none" });
  });
  aside.addEventListener("dragend", () => {
    if (dragged) dragged.classList.remove("being-dragged");
    dragged = null;
    aside.classList.remove("dragging");
    for (const z of aside.querySelectorAll(".drop-over")) z.classList.remove("drop-over");
    regroup(true);
  });

  // ---- The row the address names ----
  // Shown whatever the view: its group unfolded if it was folded (and kept
  // so, as a click on its heading would), the row opened on its recent
  // history, brought into view and marked for a moment. It is headed by its
  // title, not the name the link said, so the mark is what tells you it is
  // the one. After htmx has set up the page, so the row's history loads.
  function showNamedRow() {
    if (!location.hash.startsWith("#row-")) return;
    const name = decodeURIComponent(location.hash.slice("#row-".length));
    const row = [...list.querySelectorAll(".row")].find((r) => r.dataset.name === name);
    if (!row) return;
    const fold = row.closest(".group")?.querySelector(".group-head")?.dataset.fold;
    if (row.closest(".group")?.dataset.key === "held") {
      heldShown = true;
      regroup(true);
    } else if (fold && view.folded.includes(fold)) {
      view.folded = view.folded.filter((k) => k !== fold);
      save();
      regroup(true);
    }
    if (!row.classList.contains("open")) {
      row.classList.add("open");
      htmx.trigger(row.querySelector(".row-log"), "row-open");
    }
    row.scrollIntoView({ block: "nearest" });
    row.classList.remove("named");
    void row.offsetWidth;  // so the mark shows again for the same row
    row.classList.add("named");
    // Shown once: the address loses its name, so the page's next reload (for
    // a new row, say) does not open the row again, which would hold the order.
    history.replaceState(null, "", location.pathname + location.search);
  }
  window.addEventListener("load", showNamedRow);
  window.addEventListener("hashchange", showNamedRow);

  // ---- Rows open when the page reloaded itself for an update ----
  // base.html notes them before it reloads; they open again, each on its
  // recent history.
  window.addEventListener("load", () => {
    const names = JSON.parse(sessionStorage.getItem("usher.openRows") || "[]");
    sessionStorage.removeItem("usher.openRows");
    for (const row of list.querySelectorAll(".row")) {
      if (!names.includes(row.dataset.name) || row.classList.contains("open")) continue;
      row.classList.add("open");
      htmx.trigger(row.querySelector(".row-log"), "row-open");
    }
  });

  regroup(true);
})();

// The usher agent's chat opens at its latest message and follows new ones as
// they come. Scrolled up to read, you stay where you are, and a "Jump to
// latest" button shows over its foot, in the accent once something new has
// come below. A message, brief or new chat of yours follows again, to show
// its answer. The poll swaps the whole log (_usher_log.html), so the place
// read is put back each time, before the page is drawn. "Earlier messages"
// swaps it too, with more above: the place read is kept from the foot, so
// what you were reading stays where it was, and the earlier ones are above.
(() => {
  const NEAR = 40;  // px from the foot that still counts as at it
  const jump = document.getElementById("usher-jump");
  let log = document.getElementById("usher-log");
  const chat = log.parentElement;  // stays, while the log is swapped inside it
  let follow = true;
  let kept = 0;  // where the log was scrolled to, while not following
  let fromFoot = null;  // how far up from its foot, while earlier messages load
  const atFoot = () => log.scrollHeight - log.scrollTop - log.clientHeight <= NEAR;
  // Marked while earlier messages are out of sight above: the log's top
  // edge shows (usher.css).
  const edge = () => chat.classList.toggle("scrolled", log.scrollTop > 0);
  function toFoot() {
    log.scrollTop = log.scrollHeight;
    follow = true;
    jump.hidden = true;
    jump.classList.remove("new");
    edge();
  }
  // The log's box changes size with the window, the bar between the columns,
  // the box under it as it grows, and the first layout: one that follows
  // stays at its foot.
  const sized = new ResizeObserver(() => {
    if (follow) log.scrollTop = log.scrollHeight;
    edge();
  });
  sized.observe(log);
  // Scroll events do not bubble, and the log is a new element after each swap.
  document.addEventListener("scroll", (event) => {
    if (event.target !== log) return;
    follow = atFoot();
    kept = log.scrollTop;
    jump.hidden = follow;
    if (follow) jump.classList.remove("new");
    edge();
  }, true);
  document.addEventListener("htmx:beforeRequest", (event) => {
    const elt = event.detail.elt;
    if (elt.closest && elt.closest(".usher-say")) follow = true;
    if (elt.classList && elt.classList.contains("earlier")) fromFoot = log.scrollHeight - log.scrollTop;
  });
  document.addEventListener("htmx:afterSwap", () => {
    const swapped = document.getElementById("usher-log");
    if (!swapped || swapped === log) return;
    sized.unobserve(log);
    log = swapped;
    sized.observe(log);
    if (fromFoot !== null) {
      log.scrollTop = log.scrollHeight - fromFoot;
      fromFoot = null;
      follow = atFoot();
      kept = log.scrollTop;
      jump.hidden = follow;
      edge();
    } else if (follow) {
      toFoot();
    } else {
      log.scrollTop = kept;
      jump.hidden = false;
      jump.classList.add("new");
      edge();
    }
  });
  jump.addEventListener("click", toFoot);
  window.addEventListener("load", () => {
    if (follow) toFoot();
  });
  toFoot();
})();

// The box to talk to the usher agent grows with what is written in it, so a
// long message shows whole, up to a little under half the column (or of the
// window, where the column is as tall as what it holds); past that it
// scrolls. Sent, it is emptied (the form's reset) and back to its size. The
// log above gives way, and keeps to its foot as it does for any resize.
(() => {
  const box = document.querySelector(".usher-say textarea");
  if (!box) return;
  const column = box.closest(".usher");
  function fit() {
    box.style.height = "auto";  // its rows, so it shrinks as well as grows
    const most = 0.45 * Math.min(column.clientHeight, window.innerHeight);
    const edges = box.offsetHeight - box.clientHeight;  // its borders
    box.style.height = `${Math.max(box.offsetHeight, Math.min(box.scrollHeight + edges, most))}px`;
  }
  box.addEventListener("input", fit);
  box.form.addEventListener("reset", () => setTimeout(fit));
  window.addEventListener("resize", fit);
  fit();
})();
