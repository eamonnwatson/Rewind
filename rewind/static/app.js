"use strict";
// File names come from backups and are untrusted: everything is added as text, never as HTML.

const $ = (id) => document.getElementById(id);
const selected = new Set();
let csrf = "";
let selectionKey = "";
let generation = 0;
let timer = 0;

function h(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (value === false || value === null || value === undefined) continue;
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else node.setAttribute(name, value === true ? "" : value);
  }
  node.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

async function api(path, options = {}) {
  const headers = { "X-CSRF-Token": csrf };
  if (options.body) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(options.body);
  }
  const response = await fetch(`/api${path}`, { ...options, headers });
  const data = await response.json().catch(() => ({}));
  if (response.status === 401 && path !== "/login") showLogin();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : response.statusText);
  return data;
}

function notice(text) {
  const box = $("notice");
  box.textContent = text;
  box.hidden = false;
  clearTimeout(box.timer);
  box.timer = setTimeout(() => { box.hidden = true; }, 6000);
}

const guard = (work) => async (...args) => {
  try { await work(...args); } catch (error) {
    if (error.message !== "sign in first") notice(error.message);
  }
};

function size(bytes) {
  if (bytes === null || bytes === undefined) return "";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let n = bytes, i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i += 1; }
  return `${i ? n.toFixed(1) : n} ${units[i]}`;
}

const when = (iso) => (iso ? new Date(iso).toLocaleString() : "");
const enc = encodeURIComponent;
const snapshotUrl = (repo, id, tab, params = {}) =>
  `#/r/${enc(repo)}/s/${id}/${tab}?${new URLSearchParams(params)}`;
const table = (headings, rows) =>
  h("div", { class: "scroll" }, h("table", {}, h("tr", {}, headings.map((t) => h("th", {}, t))), rows));

function showLogin() {
  generation += 1;
  clearTimeout(timer);
  $("actions").hidden = true;
  $("busy").textContent = "";
  const password = h("input", { type: "password", autocomplete: "current-password", "aria-label": "Password" });
  $("main").replaceChildren(h("form", {
    class: "login",
    onsubmit: guard(async (event) => {
      event.preventDefault();
      csrf = (await api("/login", { method: "POST", body: { password: password.value } })).csrf;
      await route();
    }),
  }, h("label", {}, "Password"), password, h("button", {}, "Sign in")));
  password.focus();
}

// Overview --------------------------------------------------------------------

async function overview(current) {
  const data = await api("/repos");
  if (current !== generation) return;
  $("busy").textContent = data.busy;
  const cards = data.repos.map((repo) => h("a", { class: "card", href: `#/r/${enc(repo.name)}` },
    h("h2", {}, repo.name),
    h("div", {}, `${repo.snapshots} backups`),
    h("div", { class: repo.stale ? "warning" : "muted" },
      repo.latest ? `Last backup ${when(repo.latest.time)}` : "No backups yet"),
    repo.stale_locks
      ? h("div", { class: "warning" }, "Stale lock: cleanup on the source machine may be failing")
      : null,
    repo.error ? h("div", { class: "problem" }, repo.error) : null));
  $("main").replaceChildren(cards.length
    ? h("div", { class: "cards" }, cards)
    : h("p", {}, "No repositories are mounted."));
  timer = setTimeout(guard(() => overview(current)), data.busy ? 3000 : 30000);
}

// Backups list ----------------------------------------------------------------

async function backups(current, repo) {
  const { snapshots } = await api(`/repos/${enc(repo)}/snapshots`);
  if (current !== generation) return;
  const latest = snapshots.find((s) => s.state === "ready");
  const rows = snapshots.map((s) => {
    const ready = s.state === "ready";
    const count = (kind, sign) => h("td", { class: `num ${kind}` }, s[kind] === null ? "" : `${sign}${s[kind]}`);
    const took = s.summary.backup_end
      ? `${Math.round((new Date(s.summary.backup_end) - new Date(s.summary.backup_start)) / 1000)} s` : "";
    return h("tr", {},
      h("td", {}, when(s.time), h("div", { class: "muted" }, `${s.id.slice(0, 8)} \u00b7 ${s.hostname}`),
        s.error ? h("div", { class: "problem" }, s.error) : null),
      h("td", { class: "path" }, s.paths.join(", ")),
      count("added", "+"), count("modified", ""), count("removed", "-"),
      h("td", { class: "num" }, size(s.summary.data_added)),
      h("td", { class: "num" }, took),
      h("td", {}, ready
        ? h("div", { class: "bar" },
          h("a", { href: snapshotUrl(repo, s.id, "changes") }, "What changed"),
          h("a", { href: snapshotUrl(repo, s.id, "browse") }, "Browse"))
        : h("span", { class: "muted" }, s.state === "error" ? "Failed" : "Indexing\u2026")));
  });
  $("main").replaceChildren(
    h("h2", {}, `${repo} backups`),
    h("div", { class: "bar" },
      latest ? h("a", { href: snapshotUrl(repo, latest.id, "browse") }, "Browse latest") : null),
    table(["When", "Folders backed up", "New", "Changed", "Removed", "Data added", "Took", ""], rows));
  if (snapshots.some((s) => s.state === "pending" || (s.state === "ready" && s.compared_to === null && !s.error))) {
    timer = setTimeout(guard(() => backups(current, repo)), 3000);
  }
}

// One backup ------------------------------------------------------------------

function selectionBar(repo, id) {
  const download = h("button", {
    onclick: guard(async () => {
      const { ticket } = await api(`/repos/${enc(repo)}/snapshots/${id}/downloads`,
        { method: "POST", body: { paths: [...selected] } });
      window.location.assign(`/api/downloads/${ticket}`);
    }),
  });
  const restore = h("button", {
    onclick: guard(async () => {
      const job = await api(`/repos/${enc(repo)}/snapshots/${id}/restore`,
        { method: "POST", body: { paths: [...selected] } });
      notice(`Restoring into ${job.folder}`);
      window.location.hash = "#/restores";
    }),
  });
  const clear = h("button", {
    onclick: () => {
      selected.clear();
      document.querySelectorAll("input[type=checkbox]").forEach((box) => { box.checked = false; });
      update();
    },
  }, "Clear");
  function update() {
    download.textContent = `Download (${selected.size})`;
    restore.textContent = `Restore to NAS (${selected.size})`;
    download.disabled = restore.disabled = clear.disabled = !selected.size;
  }
  update();
  return { node: h("div", { class: "bar" }, download, restore, clear), update };
}

function checkbox(path, bar) {
  return h("input", {
    type: "checkbox", "aria-label": `Select ${path}`, checked: selected.has(path),
    onchange: (event) => {
      if (event.target.checked) selected.add(path); else selected.delete(path);
      bar.update();
    },
  });
}

async function versions(repo, path) {
  const data = await api(`/repos/${enc(repo)}/versions?path=${enc(path)}`);
  const parent = path.slice(0, path.lastIndexOf("/")) || "/";
  const rows = data.versions.map((v, i) => {
    const older = data.versions[i + 1];
    const same = older && older.size === v.size && older.mtime === v.mtime;
    return h("tr", {},
      h("td", {}, when(v.time)),
      h("td", { class: "num" }, size(v.size)),
      h("td", {}, same ? h("span", { class: "muted" }, "unchanged") : when(v.mtime)),
      h("td", {}, h("div", { class: "bar" },
        h("button", {
          class: "link",
          onclick: guard(async () => {
            const { ticket } = await api(`/repos/${enc(repo)}/snapshots/${v.snapshot}/downloads`,
              { method: "POST", body: { paths: [path] } });
            window.location.assign(`/api/downloads/${ticket}`);
          }),
        }, "Download"),
        h("a", {
          href: snapshotUrl(repo, v.snapshot, "browse", { path: parent }),
          onclick: () => $("dialog").close(),
        }, "Open folder"))));
  });
  $("dialog").replaceChildren(
    h("h3", {}, "Versions"), h("p", { class: "path" }, path),
    table(["Backup", "Size", "Modified", ""], rows),
    h("div", { class: "bar" }, h("button", { onclick: () => $("dialog").close() }, "Close")));
  $("dialog").showModal();
}

async function backup(current, repo, id, tab, params) {
  if (selectionKey !== `${repo}/${id}`) {
    selectionKey = `${repo}/${id}`;
    selected.clear();
  }
  const base = `/repos/${enc(repo)}/snapshots/${id}`;
  const meta = await api(base);
  const { snapshots } = await api(`/repos/${enc(repo)}/snapshots`);
  const path = params.get("path") || meta.start;
  const search = params.get("q") || "";
  const kind = params.get("kind") || "";
  const bar = selectionBar(repo, id);
  const changesTab = tab === "changes";

  const url = changesTab
    ? `${base}/changes?kind=${enc(kind)}&q=${enc(search)}`
    : search ? `${base}/search?q=${enc(search)}` : `${base}/files?path=${enc(path)}`;
  const first = await api(url);
  if (current !== generation) return;

  const row = (entry) => {
    const name = changesTab || search ? entry.path : entry.name;
    const label = entry.type === "dir"
      ? h("a", { href: snapshotUrl(repo, id, "browse", { path: entry.path }) }, `${name}/`)
      : h("span", {}, name, entry.type === "symlink" ? " (link)" : "");
    const gone = entry.kind === "removed";
    return h("tr", {},
      h("td", {}, gone ? null : checkbox(entry.path, bar)),
      changesTab ? h("td", { class: entry.kind }, entry.kind) : null,
      h("td", { class: "path" }, gone ? h("span", {}, name) : label),
      changesTab ? null : h("td", {}, when(entry.mtime)),
      h("td", { class: "num" }, size(entry.size)),
      h("td", {}, entry.type === "file"
        ? h("button", { class: "link", onclick: guard(() => versions(repo, entry.path)) }, "Versions")
        : null));
  };

  const listing = table(
    changesTab ? ["", "Change", "Path", "Size", ""] : ["", "Name", "Modified", "Size", ""],
    first.rows.map(row));
  let next = first.next;
  const more = h("button", {
    hidden: next === null,
    onclick: guard(async () => {
      const data = await api(`${url}&offset=${next}`);
      listing.querySelector("table").append(...data.rows.map(row));
      next = data.next;
      more.hidden = next === null;
    }),
  }, "Show more");

  const go = (changes) => {
    window.location.hash = snapshotUrl(repo, id, tab, { path, q: search, kind, ...changes });
  };
  const box = h("input", {
    value: search, "aria-label": "Search",
    placeholder: changesTab ? "Filter these changes" : "Search file names",
  });
  const crumbs = [h("a", { href: snapshotUrl(repo, id, "browse", { path: "/" }) }, "root")];
  path.split("/").filter(Boolean).forEach((part, i, parts) => {
    crumbs.push(" / ", h("a", {
      href: snapshotUrl(repo, id, "browse", { path: `/${parts.slice(0, i + 1).join("/")}` }),
    }, part));
  });
  const compared = snapshots.find((s) => s.id === meta.compared_to);

  // replaceChildren would print a missing section as the word "null".
  $("main").replaceChildren(...[
    h("div", { class: "bar" },
      h("a", { href: `#/r/${enc(repo)}` }, "\u2190 All backups"),
      h("strong", {}, when(meta.time)),
      h("span", { class: "muted" },
        `${id.slice(0, 8)} \u00b7 ${meta.total_files} files \u00b7 ${size(meta.total_bytes)}`)),
    h("div", { class: "muted" }, `Backed up: ${meta.paths.join(", ")}`),
    meta.excludes.length ? h("div", { class: "muted" }, `Excluded: ${meta.excludes.join(", ")}`) : null,
    h("div", { class: "bar" },
      h("a", { href: snapshotUrl(repo, id, "changes") }, "What this run backed up"),
      h("a", { href: snapshotUrl(repo, id, "browse") }, "Browse files"),
      h("form", { onsubmit: (e) => { e.preventDefault(); go({ q: box.value }); } }, box)),
    changesTab
      ? h("div", { class: "bar" },
        ["", "added", "modified", "removed"].map((k) =>
          h("button", { class: kind === k ? "on" : "", title: k === "modified" ? "Size or modified time differs" : null,
            onclick: () => go({ kind: k }) }, k || "all")),
        h("span", { class: "muted" }, comparisonNote(meta, compared)))
      : search
        ? h("div", { class: "muted" }, `Results for "${search}"`)
        : h("div", { class: "bar" }, h("span", {}, crumbs)),
    bar.node,
    listing,
    first.rows.length || (changesTab && meta.compared_to === null)
      ? null : h("p", { class: "muted" }, "Nothing here."),
    h("div", { class: "bar" }, more),
  ].filter(Boolean));
  if (changesTab && meta.compared_to === null && !meta.error) timer = setTimeout(route, 3000);
}

function comparisonNote(meta, compared) {
  if (meta.compared_to === null) {
    return meta.error ? `Could not compare: ${meta.error}` : "Not compared yet. Rewind is still working on it.";
  }
  return compared
    ? `Compared with the backup of ${when(compared.time)}. Modified means the size or time differs.`
    : "No earlier backup of these folders, so everything counts as new";
}

// Restores --------------------------------------------------------------------

async function restores(current) {
  const { jobs } = await api("/jobs");
  if (current !== generation) return;
  const rows = jobs.map((job) => h("tr", {},
    h("td", { class: "path" }, job.folder),
    h("td", {}, `${job.items} item(s)`),
    h("td", { class: job.state === "failed" ? "problem" : "" }, job.state,
      job.error ? h("div", {}, job.error) : null),
    h("td", {}, h("progress", { max: 1, value: job.progress }))));
  $("main").replaceChildren(
    h("h2", {}, "Restores"),
    h("p", { class: "muted" }, "Each restore gets its own folder in the restores share. This list clears when Rewind restarts."),
    jobs.length ? table(["Folder", "Items", "State", "Progress"], rows) : h("p", {}, "No restores yet."));
  if (jobs.some((j) => j.state === "queued" || j.state === "running")) {
    timer = setTimeout(guard(() => restores(current)), 2000);
  }
}

// Routing ---------------------------------------------------------------------

const route = guard(async () => {
  generation += 1;
  clearTimeout(timer);
  const current = generation;
  const session = await api("/session");
  csrf = session.csrf;
  $("version").textContent = session.version;
  $("actions").hidden = false;
  $("busy").textContent = "";
  const [location, query = ""] = window.location.hash.slice(1).split("?");
  const parts = location.split("/").filter(Boolean).map(decodeURIComponent);
  if (parts[0] === "r" && parts[2] === "s") {
    await backup(current, parts[1], parts[3], parts[4] || "browse", new URLSearchParams(query));
  } else if (parts[0] === "r") {
    await backups(current, parts[1]);
  } else if (parts[0] === "restores") {
    await restores(current);
  } else {
    await overview(current);
  }
});

$("logout").addEventListener("click", guard(async () => {
  await api("/logout", { method: "POST" });
  showLogin();
}));
$("rescan").addEventListener("click", guard(async () => {
  await api("/refresh", { method: "POST" });
  notice("Checking the repositories now");
  setTimeout(route, 2000);
}));
window.addEventListener("hashchange", route);
route();
