// Comments on lines of a diff, sent as one message. Click a line's number in
// the changes (_changes.html), or drag over several, and write under it. The
// comments stand under their lines and, over the reply box or the box for
// what comes next, in a list to change or drop them (.comments); they go
// with the next message sent from there, each with its file, its lines and
// their code. Until then they are kept in the browser, per project, as drafts
// are, so ones made on the changes' own page show beside the card too.

const commentsKey = (project) => `usher-comments:${project}`;
function readComments(project) {
  try {
    const kept = JSON.parse(localStorage.getItem(commentsKey(project)) || "[]");
    return Array.isArray(kept) ? kept : [];
  } catch {
    return [];
  }
}
function keepComments(project, comments) {
  if (comments.length) localStorage.setItem(commentsKey(project), JSON.stringify(comments));
  else localStorage.removeItem(commentsKey(project));
  drawComments();
}
function changeComment(project, id, text) {
  keepComments(project, readComments(project).map((c) => (c.id === id ? { ...c, text } : c)));
}
function dropComments(project, ids) {
  keepComments(project, readComments(project).filter((c) => !ids.includes(c.id)));
}

// Which lines a comment is on: by the file as it is now, or, for lines that
// are gone, as it was.
function linesOf(comment) {
  const numbered = comment.lines.filter((l) => l.n);
  const now = numbered.filter((l) => !l.old);
  const at = now.length ? now : numbered;
  const [a, b] = [at[0].n, at[at.length - 1].n];
  return `${now.length ? "" : "removed "}${a === b ? `line ${a}` : `lines ${a}-${b}`}`;
}
// The message: what you typed, then each comment under its lines' code.
function withComments(typed, comments) {
  const parts = comments.map((c) => {
    const code = c.lines.map((l) => l.text).join("\n");
    const longest = Math.max(2, ...[...code.matchAll(/`+/g)].map((run) => run[0].length));
    const fence = "`".repeat(longest + 1);
    const where = `On \`${c.file}\`, ${linesOf(c)}${c.at ? ` (in ${c.at})` : ""}:`;
    return `${where}\n\n${fence}diff\n${code}\n${fence}\n\n${c.text}`;
  });
  return [typed.trim(), ...parts].filter(Boolean).join("\n\n");
}

function element(tag, className, text = "") {
  const made = document.createElement(tag);
  made.className = className;
  made.textContent = text;
  return made;
}
function commentButton(text, title, act, className = "link") {
  const button = element("button", className, text);
  button.type = "button";
  button.title = title;
  button.addEventListener("click", act);
  return button;
}
// A box to write a comment in, or change one. ⌘↩ saves it; Esc closes it
// unless that would lose words.
function commentEditor(text, save, close) {
  const box = element("div", "comment-edit");
  const words = element("textarea", "");
  words.rows = 2;
  words.value = words.defaultValue = text;
  words.placeholder = "Comment (⌘↩ to save; it goes with your next message)";
  words.setAttribute("aria-label", "Comment on these lines");
  const done = () => {
    const written = words.value.trim();
    box.remove();
    if (written) save(written);
    else close();
  };
  const leave = () => {
    box.remove();
    close();
  };
  words.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
      event.preventDefault();
      event.stopPropagation();
      done();
    } else if (event.key === "Escape") {
      event.preventDefault();  // Esc on the page stops a session at work
      event.stopPropagation();
      if (words.value === text) leave();
    }
  });
  const buttons = element("div", "buttons");
  buttons.append(
    commentButton("Save comment", "Keep it for your next message (⌘↩)", done, "primary"),
    commentButton("Cancel", "Close this box", leave, ""),
  );
  box.append(words, buttons);
  return box;
}
// A saved comment, under its lines or in the list over a reply box.
function commentNote(project, comment, named) {
  const note = element("div", "comment-note");
  if (named) {
    const file = comment.file.split("/").pop();
    const where = element("span", "comment-where", `${file}, ${linesOf(comment)}`);
    where.title = `${comment.file}\n\n${comment.lines.map((l) => l.text).join("\n")}`;
    note.append(where);
  }
  note.append(
    element("span", "comment-text", comment.text),
    commentButton("change", "Change this comment", () => {
      const editor = commentEditor(
        comment.text,
        (text) => changeComment(project, comment.id, text),
        drawComments,
      );
      note.replaceWith(editor);
      editor.querySelector("textarea").focus();
    }),
    commentButton("×", "Drop this comment", () => dropComments(project, [comment.id])),
  );
  return note;
}

const isLine = (el) => el.matches("span[data-n]");
function lineOf(span) {
  const n = Number(span.dataset.n) || null;
  return { n, old: span.classList.contains("d-del"), text: span.textContent };
}
// The last of a comment's lines in a file's diff, if they are all still
// there as they were; once the code has moved on, only the list shows it.
function lastLineOf(comment, file) {
  const spans = [...file.querySelectorAll("pre.diff > span")];
  const same = (span, line) => {
    const now = span && lineOf(span);
    return now && now.n === line.n && now.old === line.old && now.text === line.text;
  };
  const first = spans.findIndex((_, i) => comment.lines.every((line, j) => same(spans[i + j], line)));
  return first < 0 ? null : spans[first + comment.lines.length - 1];
}
// Draw every comment on the page again. A box being written in stays.
function drawComments() {
  for (const list of document.querySelectorAll(".comments[data-comments]")) {
    if (list.querySelector(".comment-edit")) continue;
    const project = list.dataset.comments;
    const comments = readComments(project);
    list.hidden = !comments.length;
    const n = `${comments.length} comment${comments.length === 1 ? "" : "s"}`;
    const said = "away" in list.dataset ? `${n}, to go with your next message on its session's page.` : `${n}, sent with your message:`;
    list.replaceChildren(
      element("p", "note", said),
      ...("away" in list.dataset ? [] : comments.map((c) => commentNote(project, c, true))),
    );
  }
  for (const view of document.querySelectorAll(".change-view[data-project]")) {
    view.querySelectorAll("pre.diff > .comment-note").forEach((note) => note.remove());
    const files = [...view.querySelectorAll(".change-file")];
    for (const comment of readComments(view.dataset.project)) {
      const file = files.find((f) => f.dataset.path === comment.file);
      if (!file || (view.dataset.at || "") !== comment.at) continue;
      let last = lastLineOf(comment, file);
      while (last?.nextElementSibling?.matches(".comment-note")) last = last.nextElementSibling;
      last?.after(commentNote(view.dataset.project, comment, false));
    }
  }
}
document.addEventListener("htmx:load", drawComments);
window.addEventListener("storage", (event) => {
  if (!event.key || event.key.startsWith("usher-comments:")) drawComments();
});

// Picking the lines: by their numbers, so the code itself can still be
// selected and copied.
let picking = null;
function pickedLines() {
  const spans = [...picking.pre.querySelectorAll(":scope > span")];
  const [a, b] = [spans.indexOf(picking.from), spans.indexOf(picking.to)].sort((x, y) => x - y);
  return spans.slice(a, b + 1);
}
function markPicked() {
  const picked = new Set(pickedLines());
  picking.pre.querySelectorAll(":scope > span").forEach((span) => span.classList.toggle("picked", picked.has(span)));
}
document.addEventListener("pointerdown", (event) => {
  const line = event.target.closest && event.target.closest(".change-view[data-project] pre.diff > span[data-n]");
  if (!line || event.button !== 0) return;
  const number = parseFloat(getComputedStyle(line, "::before").width);
  if (event.clientX - line.getBoundingClientRect().left > number) return;
  event.preventDefault();
  picking = { pre: line.parentElement, from: line, to: line };
  markPicked();
});
document.addEventListener("pointermove", (event) => {
  if (!picking) return;
  const over = document.elementFromPoint(event.clientX, event.clientY);
  const line = over && over.closest("pre.diff > span[data-n]");
  if (!line || line.parentElement !== picking.pre || line === picking.to) return;
  picking.to = line;
  markPicked();
});
document.addEventListener("pointercancel", () => {
  picking?.pre.querySelectorAll(".picked").forEach((span) => span.classList.remove("picked"));
  picking = null;
});
document.addEventListener("pointerup", () => {
  if (!picking) return;
  const { pre } = picking;
  const spans = pickedLines();
  picking = null;
  const view = pre.closest(".change-view");
  // Another box left empty goes; one with words in it stays.
  view.querySelectorAll("pre.diff .comment-edit").forEach((open) => {
    if (open.querySelector("textarea").value.trim()) return;
    open.closest("pre").querySelectorAll(".picked").forEach((span) => {
      if (!spans.includes(span)) span.classList.remove("picked");
    });
    open.remove();
  });
  const unmark = () => spans.forEach((span) => span.classList.remove("picked"));
  const comment = {
    id: crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`,
    file: pre.closest(".change-file").dataset.path,
    at: view.dataset.at || "",
    lines: spans.map(lineOf),
  };
  const project = view.dataset.project;
  const editor = commentEditor("", (text) => {
    unmark();
    keepComments(project, [...readComments(project), { ...comment, text }]);
  }, unmark);
  spans.filter(isLine).at(-1).after(editor);
  editor.querySelector("textarea").focus();
});

// Whether the page's card, or its box for what comes next, has comments
// waiting: then a key does not send or close past them, as with a draft.
function commentsWaiting() {
  const list = document.querySelector("#focus .comments");
  return list ? readComments(list.dataset.comments) : [];
}
// They go with a reply, one the card offers included, and with a message
// from the box under a session at work. Not with "New task": a task starts
// from the main branch, without the lines they are on.
let going = null;
document.addEventListener("htmx:configRequest", (event) => {
  const { elt, path, parameters, verb } = event.detail;
  const list = elt.closest && elt.closest("#focus .card, #focus .next")?.querySelector(".comments");
  if (verb !== "post" || !list || !/^\/cards\/\d+\/reply$|^\/projects\/[^/]+\/instruct$/.test(path)) return;
  const project = list.dataset.comments;
  const comments = readComments(project);
  if (!comments.length) return;
  const typed = String(parameters.text || "");
  parameters.text = withComments(typed, comments);
  going = { elt, project, typed, ids: comments.map((c) => c.id), xhr: null };
});
document.addEventListener("htmx:beforeRequest", (event) => {
  if (going && event.detail.elt === going.elt && !going.xhr) going.xhr = event.detail.xhr;
});
// Sent, they are done with. A message the hub refused comes back with its
// words in the box: only yours, since the comments are still in the list.
document.addEventListener("htmx:afterSettle", (event) => {
  if (!going || event.detail.xhr !== going.xhr) return;
  const { project, typed, ids, xhr } = going;
  going = null;
  if (!xhr.getResponseHeader("X-Usher-Unsent")) {
    dropComments(project, ids);
    return;
  }
  const form = document.querySelector("#focus form[data-unsent]");
  if (!form) return;
  form.querySelector("textarea").value = typed;
  if (typed.trim()) localStorage.setItem(`usher-draft:${form.dataset.draft}`, typed);
  else localStorage.removeItem(`usher-draft:${form.dataset.draft}`);
});
// "Merge and close" sends none of them, and the task goes: ask first.
document.addEventListener("htmx:confirm", (event) => {
  const n = event.detail.elt.matches(".merge-close") ? commentsWaiting().length : 0;
  if (n && !confirm(`Your ${n} comment${n === 1 ? "" : "s"} on the changes will not be sent. Merge and close anyway?`)) {
    event.preventDefault();
  }
});
