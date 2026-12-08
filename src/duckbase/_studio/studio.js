// Студия duckbase: данные таблиц через /api/… сервера студии (он сам ходит в Postgres), файлы и состояние — через /studio/….
// Запросы SQL строит core.mjs: там нет работы со страницей, и его проверяют тесты.
import {
  NAME_HINT,
  NAME_RE,
  TYPES,
  addColumnSQL,
  affected,
  alterColumnSQL,
  bytes,
  createTableSQL,
  dateText,
  deleteSQL,
  dropColumnSQL,
  findByKey,
  flagsSQL,
  guessKind,
  insertSQL,
  isReadOnly,
  kindOf,
  localTime,
  number,
  numberText,
  pgSize,
  pkSQL,
  plural,
  qi,
  ql,
  raw,
  renameTableSQL,
  rowKey,
  sameColumns,
  selectSQL,
  shortType,
  timeText,
  toCSV,
  toObjects,
  updateSQL,
  viewSQL,
  whereSQL,
} from "./core.mjs";

const $ =(sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const html = (v) =>
  String(v).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const ico = (name, cls = "") => `<svg class="ico ${cls}" aria-hidden="true"><use href="icons.svg#${name}"/></svg>`;
const enc = encodeURIComponent;
const INTERNAL = "/* studio */ ";
// Полный адрес без логина и пароля: если страницу открыли ссылкой вида http://имя:пароль@…, браузер
// отказывается делать запросы по относительным адресам.
const here = (path) => location.origin + path;

const view = $("#view");
const sheet = $("#sheet");
const app = $("#app");
const side = $("#side");

const S = {
  tables: [],
  counts: {},
  project: null,
  table: null,
  tab: "rows",
  cols: [],
  pk: [],
  page: 1,
  per: 50,
  sort: null,
  dir: "ASC",
  search: "",
  rows: [],
  total: 0,
  xray: false,
  selected: null,
  tabs: JSON.parse(sessionStorage.getItem("studio.tabs") || "[]"),
  sel: new Set(),
  widths: {},
  edits: {},
  confirm: false,
  queryText: sessionStorage.getItem("studio.query") || "",
  queryArmed: false,
  seq: 0,
};

// ---------- запросы ----------
// Свой заголовок есть у каждого вызова: сервер студии без него не выполняет ничего, кроме раздачи файлов страницы.
// Чужая страница или ссылка поставить его не может.
const HEADERS = { "X-Duckbase-Studio": "1" };
async function api(path, form) {
  let res;
  try {
    res = await fetch(here(path), form ? { method: "POST", body: new URLSearchParams(form), headers: HEADERS } : { headers: HEADERS });
  } catch {
    throw new Error("Сервер студии не отвечает. Проверьте, что команда duckbase studio ещё запущена.");
  }
  let data = null;
  try {
    data = await res.json();
  } catch {
    /* не JSON — разберём по коду ответа */
  }
  if (!res.ok || (data && data.error)) {
    const err = new Error(data && data.error ? String(data.error).replace(/^pq:\s*/, "") : `Сервер студии ответил кодом ${res.status}`);
    // у отказов самой студии есть поле status; без него ошибку вернула сама база
    err.db = Boolean(data && data.error) && !("status" in data);
    throw err;
  }
  return data;
}
const runSQL = (sql, internal = false) => api("/api/query", { query: (internal ? INTERNAL : "") + sql });
const sentence = (s) => (/[.!?…]$/.test(s) ? s : s + ".");
// Откуда ошибка: текст базы помечается, свой текст студии идёт как есть.
const why = (e) => sentence(e.db ? `База ответила: ${e.message}` : e.message);
const view$ = () => ({ table: S.table, cols: S.cols, search: S.search, sort: S.sort, dir: S.dir, per: S.per, page: S.page });
function download(name, type, text) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([text], { type }));
  a.download = name;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

// ---------- оформление значений ----------
function cell(value, kind, type) {
  if (value === null || value === undefined) return '<span class="cell-null">пусто</span>';
  if (kind === "bool" || typeof value === "boolean") {
    const yes = value === true || value === "true";
    return `<span class="cell-bool ${yes ? "yes" : "no"}">${ico(yes ? "check" : "minus", "sm")}${yes ? "да" : "нет"}</span>`;
  }
  if (kind === "time") {
    const t = timeText(value, type);
    if (t !== null) return html(t);
  }
  if (kind === "json" || typeof value === "object") return `<span class="cell-json">${html(raw(value))}</span>`;
  if (kind === "num") {
    const t = numberText(value);
    if (t !== null) return html(t);
  }
  if (value === "") return '<span class="cell-null">пустая строка</span>';
  return html(value);
}

// ---------- сообщения ----------
function toast(text, error = false, action = null) {
  const el = document.createElement("div");
  el.className = "toast" + (error ? " error" : "") + (action ? " has-action" : "");
  el.setAttribute("role", error ? "alert" : "status");
  el.innerHTML = `${ico(error ? "alert-circle" : "circle-check")}<span>${html(text)}</span>${action ? `<button type="button">${html(action.label)}</button>` : ""}`;
  if (action)
    $("button", el).addEventListener("click", () => {
      el.remove();
      action.run();
    });
  $("#toasts").replaceChildren(el);
  setTimeout(() => el.remove(), error || action ? 7000 : 3200);
}
// Сообщение с кнопкой «Отменить» относится к строкам, которые были на экране: при смене вида оно убирается.
const dropUndo = () => $("#toasts .toast.has-action")?.remove();
const stateBlock = (title, text, action = "", error = false) =>
  `<div class="state ${error ? "error" : ""}"><strong>${html(title)}</strong><p>${html(text)}</p>${action}</div>`;
function skeleton(cols = 5, rows = 8) {
  const widths = [38, 64, 52, 30, 58, 44];
  const tr = `<tr>${Array.from({ length: cols }, (_, i) => `<td><span style="width:${widths[i % 6]}%"></span></td>`).join("")}</tr>`;
  return `<table class="grid static skeleton" aria-hidden="true"><tbody>${tr.repeat(rows)}</tbody></table>`;
}

// ---------- боковая колонка ----------
async function loadSide() {
  const conn = $("#conn");
  try {
    const [objects, info, project] = await Promise.all([
      api("/api/objects"),
      api("/api/connection"),
      api("/studio/project").catch(() => null),
    ]);
    S.project = project;
    S.conn = info;
    S.readonly = Boolean(project?.readonly);
    app.classList.toggle("readonly", S.readonly);
    $("#ro-bar").hidden = !S.readonly;
    // студия не показывает чужую базу под именем проекта, даже если DSN в файле настроек указывает не туда
    if (project?.database && info.current_database !== project.database) {
      const err = new Error(
        `Студия проекта «${project.project}» ждёт базу «${project.database}», а подключилась к базе «${info.current_database}». ` +
          "Проверьте DUCKBASE_DSN в файле настроек проекта.",
      );
      err.title = "Подключена не та база";
      throw err;
    }
    S.tables = (objects.public?.table || []).map((t) => t.name);
    S.tabs = S.tabs.filter((t) => S.tables.includes(t));
    const version = (info.version || "").match(/PostgreSQL ([\d.]+)/)?.[1];
    conn.classList.remove("down");
    const name = project?.project && project.project !== info.current_database ? `проект ${project.project}, база ` : "";
    $(".conn-text", conn).textContent = `${name}${info.current_database}, роль ${info.current_user}${version ? ", Postgres " + version : ""}`;
    renderTables();
    loadCounts();
  } catch (e) {
    conn.classList.add("down");
    $(".conn-text", conn).textContent = "нет связи с базой";
    $("#table-list").innerHTML = `<li class="list-note">${html(e.message)}</li>`;
    throw e;
  }
}
async function loadCounts() {
  try {
    const meta = await runSQL(
      "select c.relname, pg_total_relation_size(c.oid) from pg_class c join pg_namespace n on n.oid = c.relnamespace " +
        "where n.nspname = 'public' and c.relkind in ('r','p')",
      true,
    );
    // точный подсчёт — только для небольших таблиц: на большой он занял бы секунды
    const small = meta.rows.filter((r) => Number(r[1]) < 16 * 1024 * 1024).map((r) => r[0]);
    if (!small.length) return;
    const res = await runSQL(small.map((t) => `select ${ql(t)}, count(*) from ${qi(t)}`).join(" union all "), true);
    S.counts = Object.fromEntries(res.rows.map(([name, n]) => [name, Number(n)]));
    renderTables();
  } catch {
    /* счётчики — удобство: без них список таблиц остаётся рабочим */
  }
}
function renderTables() {
  const filter = $("#table-filter").value.trim().toLowerCase();
  const list = S.tables.filter((t) => t.toLowerCase().includes(filter));
  $("#table-list").innerHTML = list.length
    ? list
        .map((t) => {
          const cur = t === S.table && S.section === "data";
          return (
            `<li class="table-item"><a class="table-link" href="#/data/${enc(t)}" ${cur ? 'aria-current="true"' : ""}>` +
            `${ico("table", "sm")}<span class="name">${html(t)}</span><span class="count">${t in S.counts ? number(S.counts[t]) : ""}</span></a>` +
            `${cur ? `<button class="table-more" type="button" id="table-more" aria-label="Действия с таблицей ${html(t)}">${ico("dots-vertical", "sm")}</button>` : ""}</li>`
          );
        })
        .join("")
    : `<li class="list-note">${S.tables.length ? "Такой таблицы нет." : "В базе пока нет таблиц."}</li>`;
  $("#table-more")?.addEventListener("click", (e) => openMenu(e.currentTarget, tableMenu()));
}

// ---------- раздел «Данные»: редактор таблиц ----------
const TABS = [
  ["rows", "Строки"],
  ["structure", "Устройство"],
  ["indexes", "Индексы"],
  ["constraints", "Ограничения"],
];
function sqlHTML(sql) {
  return html(sql).replace(
    /\b(SELECT|FROM|WHERE|ORDER BY|LIMIT|OFFSET|UPDATE|SET|RETURNING|AND|OR|ILIKE|IN|IS NOT DISTINCT FROM|ASC|DESC|NOT NULL|NULL|INSERT INTO|VALUES|DELETE|ALTER TABLE|ALTER COLUMN|ADD COLUMN|DROP COLUMN|DROP DEFAULT|DROP|RENAME COLUMN|RENAME TO|TO|CREATE TABLE|PRIMARY KEY|GENERATED BY DEFAULT AS IDENTITY|DEFAULT VALUES|DEFAULT)\b/g,
    '<span class="kw">$1</span>',
  );
}

// Всплывающее меню у кнопки: пункты — { label, icon, run, danger, current } или "-" (разделитель).
let menuEl = null;
function closeMenu() {
  menuEl?.remove();
  menuEl = null;
}
function openMenu(anchor, items) {
  const again = menuEl?.anchor === anchor;
  closeMenu();
  if (again) return;
  const el = document.createElement("div");
  el.className = "menu";
  el.setAttribute("role", "menu");
  el.anchor = anchor;
  el.innerHTML = items
    .map((it, i) =>
      it === "-"
        ? '<div class="menu-sep" role="separator"></div>'
        : `<button type="button" role="menuitem" data-i="${i}" class="${it.danger ? "danger" : ""}" ${it.current ? 'aria-current="true"' : ""}>${ico(it.icon || "minus", "sm")}<span>${html(it.label)}</span></button>`,
    )
    .join("");
  document.body.append(el);
  const r = anchor.getBoundingClientRect();
  const w = el.offsetWidth;
  const h = el.offsetHeight;
  el.style.left = Math.max(8, Math.min(r.right - w, innerWidth - w - 8, Math.max(r.left, 8))) + "px";
  el.style.top = (r.bottom + 6 + h > innerHeight ? Math.max(8, r.top - h - 6) : r.bottom + 6) + "px";
  if (r.left + w <= innerWidth - 8) el.style.left = r.left + "px";
  $$("button", el).forEach((b) =>
    b.addEventListener("click", () => {
      closeMenu();
      items[Number(b.dataset.i)].run();
    }),
  );
  menuEl = el;
  $("button", el)?.focus({ preventScroll: true });
}
document.addEventListener("pointerdown", (e) => {
  if (menuEl && !menuEl.contains(e.target) && !menuEl.anchor.contains(e.target)) closeMenu();
});

// Открытые таблицы — вкладки над сеткой; запоминаются до закрытия окна.
function saveTabs() {
  sessionStorage.setItem("studio.tabs", JSON.stringify(S.tabs));
}
function tabStrip() {
  return `<div class="tabstrip">
    <button class="btn icon ghost" type="button" id="side-collapse" aria-label="Свернуть или развернуть меню">${ico(app.classList.contains("rail") ? "layout-sidebar-left-expand" : "layout-sidebar-left-collapse")}</button>
    <div class="ttabs">
      ${S.tabs
        .map(
          (t) =>
            `<div class="ttab" ${t === S.table ? 'aria-current="page"' : ""}><a class="ttab-link" href="#/data/${enc(t)}">${ico("table", "sm")}<span>${html(t)}</span></a>` +
            `<button class="ttab-x" type="button" data-close="${html(t)}" aria-label="Закрыть вкладку ${html(t)}">${ico("x", "sm")}</button></div>`,
        )
        .join("")}
      <button class="btn icon ghost" type="button" id="tab-new" aria-label="Открыть ещё таблицу">${ico("plus", "sm")}</button>
    </div>
    <div class="seg" role="tablist" aria-label="Что показать">
      ${TABS.map(([id, label]) => `<button class="seg-btn" role="tab" type="button" data-tab="${id}" aria-selected="${id === S.tab}">${label}</button>`).join("")}
    </div>
  </div>`;
}
function wireTabStrip() {
  $("#side-collapse").addEventListener("click", () => {
    if (matchMedia("(max-width: 1180px)").matches) return setDrawer(true);
    app.classList.toggle("rail");
    $("#side-collapse").innerHTML = ico(app.classList.contains("rail") ? "layout-sidebar-left-expand" : "layout-sidebar-left-collapse");
  });
  $$("[data-close]", view).forEach((b) =>
    b.addEventListener("click", () => {
      const name = b.dataset.close;
      const at = S.tabs.indexOf(name);
      S.tabs = S.tabs.filter((t) => t !== name);
      saveTabs();
      if (name !== S.table) return b.closest(".ttab").remove();
      const next = S.tabs[Math.min(at, S.tabs.length - 1)];
      S.table = null;
      if (next) location.hash = `#/data/${enc(next)}`;
      else {
        S.noTable = true; // последняя вкладка закрыта: не открываем таблицу заново сами
        history.replaceState(null, "", "#/data");
        route();
      }
    }),
  );
  $("#tab-new").addEventListener("click", (e) => {
    const rest = S.tables.filter((t) => !S.tabs.includes(t));
    openMenu(e.currentTarget, [
      ...rest.map((t) => ({ label: t, icon: "table", run: () => (location.hash = `#/data/${enc(t)}`) })),
      ...(rest.length ? ["-"] : []),
      ...(S.readonly ? [] : [{ label: "Новая таблица", icon: "table-plus", run: openTableNew }]),
    ]);
  });
  $$(".seg-btn", view).forEach((b) => b.addEventListener("click", () => (location.hash = `#/data/${enc(S.table)}${b.dataset.tab === "rows" ? "" : "/" + b.dataset.tab}`)));
}
async function openTable(name, tab) {
  const changed = name !== S.table;
  S.table = name;
  S.noTable = false;
  S.tab = TABS.some(([id]) => id === tab) ? tab : "rows";
  if (changed) Object.assign(S, { page: 1, sort: null, dir: "ASC", search: "", cols: [], pk: [], rows: [], total: 0, xray: false });
  dropUndo();
  S.sel = new Set();
  if (!S.tabs.includes(name)) {
    S.tabs.push(name);
    saveTabs();
  }
  closeSheet();
  closeMenu();
  renderTables();
  view.innerHTML = `${tabStrip()}<div class="view" id="pane"></div>`;
  wireTabStrip();
  const my = ++S.seq;
  try {
    if (changed || !S.cols.length) {
      const [cols, cons, info, auto, key] = await Promise.all([
        api(`/api/tables/${enc(name)}`),
        api(`/api/tables/${enc(name)}/constraints`),
        api(`/api/tables/${enc(name)}/info`),
        runSQL(flagsSQL(name), true),
        runSQL(pkSQL(name), true),
      ]);
      if (my !== S.seq) return;
      const flags = Object.fromEntries((auto.rows || []).map((r) => [r[0], { auto: r[1] === "YES", gen: r[2] === "ALWAYS" }]));
      S.cols = cols.rows.map((r) => ({ name: r[0], type: r[1], nullable: r[2] === "YES", def: r[5], comment: r[6], ...(flags[r[0]] || {}) }));
      S.pk = (key.rows || []).map((r) => r[0]);
      S.cons = cons;
      if (changed && S.pk.length) S.sort = S.pk[0];
      S.size = pgSize(info.total_size);
    }
    if (S.tab === "rows") await paneRows();
    else if (S.tab === "structure") paneStructure();
    else if (S.tab === "indexes") {
      const idx = await api(`/api/tables/${enc(name)}/indexes`);
      if (my !== S.seq) return;
      paneStatic(["Индекс", "Размер", "Определение"], (idx.rows || []).map((r) => [r[0], pgSize(r[1]), r[2]]), ["text", "text", "text"], "У таблицы нет индексов.");
    } else paneStatic(["Ограничение", "Определение"], S.cons.rows || [], ["text", "text"], "У таблицы нет ограничений.");
  } catch (e) {
    if (my !== S.seq) return;
    S.cols = []; // следующая попытка читает колонки заново
    $("#pane").innerHTML = stateBlock("Таблица не открылась", why(e), `<button class="btn" type="button" id="retry">${ico("refresh", "sm")}Повторить</button>`, true);
    $("#retry").addEventListener("click", () => openTable(name, tab));
  }
}
function paneStatic(heads, rows, kinds, empty = "Здесь пусто.") {
  $("#pane").innerHTML = rows.length
    ? `<div class="grid-wrap" style="margin-top:20px;margin-bottom:24px"><table class="grid static cards"><thead><tr>${heads
        .map((h) => `<th scope="col"><span class="th-btn">${html(h)}</span></th>`)
        .join("")}</tr></thead><tbody>${rows
        .map((r) => `<tr>${r.map((v, i) => `<td data-label="${html(heads[i])}">${cell(v, kinds[i])}</td>`).join("")}</tr>`)
        .join("")}</tbody></table></div>`
    : stateBlock(empty, "Когда они появятся в базе, студия покажет их здесь.");
}

// ---------- строки: панель над сеткой ----------
async function paneRows() {
  const names = S.cols.map((c) => c.name);
  const hint = names.slice(0, 3).join(", ") + (names.length > 3 ? "…" : "");
  $("#pane").innerHTML = `
    <div class="tbar" id="tbar">
      <label class="tfilter"><span class="sr">Найти в таблице</span>${ico("search")}
        <input id="search" type="search" placeholder="Найти по ${html(hint)}" value="${html(S.search)}" autocomplete="off" /></label>
      <button class="btn ghost" type="button" id="sort-btn" aria-label="Сортировка">${ico("arrows-sort", "sm")}<span id="sort-label"></span></button>
      <button class="btn ghost" type="button" id="xray-btn" aria-pressed="${S.xray}" aria-controls="xray">${ico("scan", "sm")}<span class="tbar-wide">Рентген</span><span class="sr">: показать запрос</span></button>
      <button class="btn icon ghost" type="button" id="more-btn" aria-label="Ещё действия с таблицей">${ico("dots-vertical", "sm")}</button>
      <button class="btn icon ghost" type="button" id="reload" aria-label="Обновить">${ico("refresh", "sm")}</button>
      <button class="btn primary" type="button" id="insert-btn">${ico("plus", "sm")}Добавить${ico("chevron-down", "sm")}</button>
    </div>
    <div class="tbar selbar" id="selbar" hidden>
      <span id="sel-count"></span>
      <button class="btn danger" type="button" id="sel-del">${ico("trash", "sm")}Удалить выбранные</button>
      <button class="btn ghost" type="button" id="sel-clear">Снять выбор</button>
    </div>
    <div id="xray"></div>
    <div class="sgrid-wrap" id="grid">${skeleton(Math.min(S.cols.length || 5, 7))}</div>
    <div class="sfoot" id="foot"></div>`;
  let timer;
  $("#search").addEventListener("input", (e) => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      if (!e.target.isConnected) return; // за это время открыли другую таблицу или раздел
      S.search = e.target.value;
      S.page = 1;
      loadRows();
    }, 260);
  });
  $("#sort-btn").addEventListener("click", (e) =>
    openMenu(e.currentTarget, [
      ...S.cols.map((c) => ({
        label: c.name + (S.sort === c.name ? (S.dir === "ASC" ? " — по возрастанию" : " — по убыванию") : ""),
        icon: S.sort === c.name ? (S.dir === "ASC" ? "sort-ascending" : "sort-descending") : "minus",
        current: S.sort === c.name,
        run: () => sortBy(c.name),
      })),
      "-",
      { label: "Без сортировки", icon: "x", run: () => sortBy(null) },
    ]),
  );
  $("#xray-btn").addEventListener("click", () => {
    S.xray = !S.xray;
    $("#xray-btn").setAttribute("aria-pressed", S.xray);
    renderXray();
  });
  $("#more-btn").addEventListener("click", (e) => openMenu(e.currentTarget, tableMenu()));
  $("#reload").addEventListener("click", () => loadRows());
  $("#insert-btn").addEventListener("click", (e) =>
    openMenu(e.currentTarget, [
      { label: "Добавить строку", icon: "row-insert-bottom", run: openInsert },
      { label: "Добавить колонку", icon: "column-insert-right", run: openColumnAdd },
    ]),
  );
  $("#sel-clear").addEventListener("click", () => {
    S.sel.clear();
    syncSelection();
  });
  $("#sel-del").addEventListener("click", confirmDeleteSelected);
  await loadRows();
}
const tableMenu = () => [
  { label: "Выгрузить CSV", icon: "download", run: exportTable },
  { label: "Устройство таблицы", icon: "columns-3", run: () => (location.hash = `#/data/${enc(S.table)}/structure`) },
  ...(S.readonly ? [] : [{ label: "Переименовать таблицу", icon: "pencil", run: openTableRename }]),
];
function sortBy(col) {
  if (col === null) S.sort = null;
  else {
    S.dir = S.sort === col && S.dir === "ASC" ? "DESC" : "ASC";
    S.sort = col;
  }
  S.page = 1;
  loadRows();
}
// Выгрузка всей таблицы с текущим поиском и сортировкой: запрос уходит один раз, файл собирается в браузере.
async function exportTable() {
  if (!S.table || !S.cols.length) return toast("Сначала откройте таблицу.", true);
  const table = S.table;
  try {
    const res = await runSQL(selectSQL(view$()), true);
    download(`${table}.csv`, "text/csv;charset=utf-8", toCSV(res.columns || [], res.rows || []));
    toast(`Выгружено: ${plural((res.rows || []).length, ["строка", "строки", "строк"])}`);
  } catch (e) {
    toast(`Таблица не выгружена. ${why(e)}`, true);
  }
}
async function loadRows(again = false) {
  const my = ++S.seq;
  dropUndo();
  const p = new URLSearchParams({ limit: S.per, offset: (S.page - 1) * S.per });
  if (S.sort) {
    p.set("sort_column", S.sort);
    p.set("sort_order", S.dir);
  }
  const cond = whereSQL(S.cols, S.search);
  if (cond) p.set("where", cond);
  // открытая запись помнится по ключу, а не по месту в списке: после перезагрузки на её месте может быть другая
  const hadSheet = !sheet.hidden && S.selected !== null;
  const openKey = hadSheet ? rowKey(S.cols, S.pk, S.rows[S.selected]) : null;
  try {
    const data = await api(`/api/tables/${enc(S.table)}/rows?${p}`);
    if (my !== S.seq) return;
    const rows = data.rows || [];
    // значения приходят по порядку колонок: если таблицу изменили мимо студии, сначала перечитываем колонки
    if (data.columns && !sameColumns(data.columns, S.cols)) {
      if (again) throw new Error("Колонки таблицы меняются прямо сейчас. Повторите через несколько секунд.");
      S.cols = [];
      closeSheet();
      return openTable(S.table, S.tab);
    }
    S.total = data.pagination?.rows_count ?? rows.length;
    if (!rows.length && S.page > 1 && !again) {
      // последнюю страницу удалили целиком: показываем новую последнюю, а не «в таблице нет строк»
      S.page = Math.max(1, Math.ceil(S.total / S.per));
      return loadRows(true);
    }
    S.rows = rows;
    S.sel = new Set();
    if (hadSheet) {
      const at = findByKey(S.cols, S.pk, S.rows, openKey);
      if (at >= 0) S.selected = at;
      else closeSheet();
    }
    if (!S.search && S.counts[S.table] !== S.total) {
      S.counts[S.table] = S.total;
      renderTables();
    }
    renderGrid();
    renderXray();
    if (hadSheet && S.selected !== null && !sheet.hidden) renderSheet();
  } catch (e) {
    if (my !== S.seq) return;
    closeSheet();
    S.rows = [];
    $("#grid").innerHTML = stateBlock("Строки не загрузились", why(e), `<button class="btn" type="button" id="retry">${ico("refresh", "sm")}Повторить</button>`, true);
    $("#retry").addEventListener("click", () => loadRows());
    $("#foot").innerHTML = "";
  }
}

// ---------- сетка ----------
const CHAR = 7.4; // ширина знака Martian Mono 13 px при ширине начертания 87,5 %
function colWidth(c) {
  const saved = S.widths[S.table]?.[c.name];
  if (saved) return saved;
  const k = kindOf(c.type);
  const base = { int: 112, num: 152, bool: 124, time: 188, json: 264, text: 240 }[k];
  // имя и тип должны читаться целиком: место под значок ключа, значок сортировки и кнопку меню
  return Math.min(380, Math.max(base, Math.round((c.name.length + shortType(c.type).length) * CHAR + 112 + (S.pk.includes(c.name) ? 24 : 0))));
}
const SEL_W = 72;
function renderGrid() {
  const grid = $("#grid");
  const sortLabel = $("#sort-label");
  if (sortLabel) sortLabel.textContent = S.sort ? `${S.sort} ${S.dir === "ASC" ? "по возрастанию" : "по убыванию"}` : "Сортировка";
  const foot = $("#foot");
  if (!S.rows.length) {
    grid.innerHTML = S.search
      ? stateBlock("Ничего не нашлось", `По словам «${S.search}» в таблице нет строк. Поиск идёт по всем колонкам.`, `<button class="btn" type="button" id="clear">Сбросить поиск</button>`)
      : stateBlock("В таблице нет строк", "Добавьте первую кнопкой «Добавить» или дождитесь, когда данные запишет приложение.");
    $("#clear")?.addEventListener("click", () => {
      S.search = "";
      $("#search").value = "";
      loadRows();
    });
    foot.innerHTML = `<span class="sfoot-info">${tableInfo()}</span>`;
    syncSelection();
    return;
  }
  const kinds = S.cols.map((c) => kindOf(c.type));
  const widths = S.cols.map(colWidth);
  const editable = S.pk.length > 0 && !S.readonly;
  const head = S.cols
    .map((c, i) => {
      const active = S.sort === c.name;
      return `<th scope="col" aria-sort="${active ? (S.dir === "ASC" ? "ascending" : "descending") : "none"}"><div class="sth">
        ${S.pk.includes(c.name) ? ico("key", "sm") : ""}<span class="sth-name">${html(c.name)}</span><span class="sth-type">${html(shortType(c.type))}</span>
        ${active ? ico(S.dir === "ASC" ? "sort-ascending" : "sort-descending", "sm sth-sort") : ""}
        <button class="sth-menu" type="button" data-col-menu="${i}" aria-label="Меню колонки ${html(c.name)}">${ico("chevron-down", "sm")}</button>
        <span class="sth-resize" data-resize="${i}" aria-hidden="true"></span></div></th>`;
    })
    .join("");
  const body = S.rows
    .map(
      (r, n) =>
        `<tr data-row="${n}" aria-selected="${n === S.selected}"><td class="sel"><input type="checkbox" data-sel="${n}" aria-label="Выбрать строку ${n + 1}" ${S.sel.has(n) ? "checked" : ""} />` +
        `<button class="row-open" type="button" data-open="${n}" aria-label="Открыть запись">${ico("arrows-diagonal", "sm")}</button></td>${r
          .map((v, i) => `<td class="${kinds[i] === "int" || kinds[i] === "num" ? "num" : ""}" data-c="${i}" data-label="${html(S.cols[i].name)}" tabindex="-1">${cell(v, kinds[i], S.cols[i].type)}</td>`)
          .join("")}</tr>`,
    )
    .join("");
  grid.innerHTML = `<table class="grid sgrid cards" style="width:${SEL_W + widths.reduce((a, b) => a + b, 0)}px"><colgroup><col style="width:${SEL_W}px" />${widths.map((w) => `<col style="width:${w}px" />`).join("")}</colgroup>
    <thead><tr><th class="sel"><input type="checkbox" id="sel-all" aria-label="Выбрать все строки на странице" /></th>${head}</tr></thead><tbody>${body}</tbody></table>`;
  grid.scrollTop = 0;

  $$("[data-col-menu]", grid).forEach((b) =>
    b.addEventListener("click", (e) => {
      const i = Number(b.dataset.colMenu);
      const c = S.cols[i];
      openMenu(e.currentTarget, [
        { label: "По возрастанию", icon: "sort-ascending", current: S.sort === c.name && S.dir === "ASC", run: () => ((S.sort = c.name), (S.dir = "ASC"), (S.page = 1), loadRows()) },
        { label: "По убыванию", icon: "sort-descending", current: S.sort === c.name && S.dir === "DESC", run: () => ((S.sort = c.name), (S.dir = "DESC"), (S.page = 1), loadRows()) },
        ...(S.readonly ? [] : ["-", { label: "Изменить колонку", icon: "pencil", run: () => openColumn(i) }]),
      ]);
    }),
  );
  $$("[data-resize]", grid).forEach((h) => h.addEventListener("pointerdown", (e) => startResize(e, Number(h.dataset.resize))));
  $("#sel-all").addEventListener("change", (e) => {
    S.sel = e.target.checked ? new Set(S.rows.map((_, n) => n)) : new Set();
    $$("[data-sel]", grid).forEach((c) => (c.checked = e.target.checked));
    syncSelection();
  });
  $$("[data-sel]", grid).forEach((c) =>
    c.addEventListener("change", () => {
      const n = Number(c.dataset.sel);
      if (c.checked) S.sel.add(n);
      else S.sel.delete(n);
      syncSelection();
    }),
  );
  $$("[data-open]", grid).forEach((b) => b.addEventListener("click", () => openSheet(Number(b.dataset.open))));
  const tbody = $("tbody", grid);
  // на телефоне строка — карточка: нажатие открывает запись целиком
  tbody.addEventListener("click", (e) => {
    const td = e.target.closest("td[data-c]");
    // нажатие внутри поля правки ставит курсор: фокус у поля не отбираем, иначе правка сбросится
    if (!td || td.classList.contains("editing")) return;
    if (matchMedia("(max-width: 700px)").matches) return openSheet(Number(td.parentElement.dataset.row));
    td.focus({ preventScroll: true });
  });
  tbody.addEventListener("dblclick", (e) => {
    const td = e.target.closest("td[data-c]");
    if (td) editCell(td, editable);
  });
  tbody.addEventListener("keydown", (e) => {
    const td = e.target.closest?.("td[data-c]");
    if (!td || td.classList.contains("editing")) return;
    const row = Number(td.parentElement.dataset.row);
    const col = Number(td.dataset.c);
    const go = (r, c) => $(`tr[data-row="${r}"] td[data-c="${c}"]`, grid)?.focus();
    if (e.key === "Enter" || e.key === "F2") {
      e.preventDefault();
      editCell(td, editable);
    } else if (e.key === "ArrowDown") (e.preventDefault(), go(row + 1, col));
    else if (e.key === "ArrowUp") (e.preventDefault(), go(row - 1, col));
    else if (e.key === "ArrowRight") (e.preventDefault(), go(row, col + 1));
    else if (e.key === "ArrowLeft") (e.preventDefault(), go(row, col - 1));
    else if (e.key === " ") (e.preventDefault(), openSheet(row));
  });

  const pages = Math.max(1, Math.ceil(S.total / S.per));
  foot.innerHTML = `
    <div class="pager">
      <button class="btn icon ghost" type="button" id="prev" aria-label="Предыдущая страница" ${S.page <= 1 ? "disabled" : ""}>${ico("chevron-left", "sm")}</button>
      <span>Страница ${number(S.page)} из ${number(pages)}</span>
      <button class="btn icon ghost" type="button" id="next" aria-label="Следующая страница" ${S.page >= pages ? "disabled" : ""}>${ico("chevron-right", "sm")}</button>
    </div>
    <label class="sr" for="per">Строк на странице</label>
    <select class="input" id="per">${[25, 50, 100].map((n) => `<option value="${n}" ${n === S.per ? "selected" : ""}>по ${n} строк</option>`).join("")}</select>
    <span class="sfoot-info">${tableInfo()}</span>`;
  $("#per").addEventListener("change", (e) => {
    S.per = Number(e.target.value);
    S.page = 1;
    loadRows();
  });
  $("#prev").addEventListener("click", () => {
    S.page--;
    loadRows();
  });
  $("#next").addEventListener("click", () => {
    S.page++;
    loadRows();
  });
  syncSelection();
}
function tableInfo() {
  const parts = [S.search ? `найдено ${number(S.total)}` : plural(S.total, ["строка", "строки", "строк"])];
  if (S.size) parts.push(S.size);
  parts.push(S.pk.length ? `ключ ${S.pk.join(" + ")}` : "без первичного ключа");
  return html(parts.join(", "));
}
function syncSelection() {
  const n = S.sel.size;
  const tbar = $("#tbar");
  if (!tbar) return;
  tbar.hidden = n > 0;
  $("#selbar").hidden = n === 0;
  $("#sel-count").textContent = `Выбрано: ${plural(n, ["строка", "строки", "строк"])}`;
  $("#sel-del").disabled = !S.pk.length;
  $("#sel-del").title = S.pk.length ? "" : "У таблицы нет первичного ключа — удалять строки можно только запросом";
  const all = $("#sel-all");
  if (all) {
    all.checked = n > 0 && n === S.rows.length;
    all.indeterminate = n > 0 && n < S.rows.length;
  }
  $$("#grid tbody tr").forEach((tr) => tr.classList.toggle("picked", S.sel.has(Number(tr.dataset.row))));
}
function startResize(e, i) {
  e.preventDefault();
  const table = $("#grid table");
  const colEl = $$("col", table)[i + 1];
  const startX = e.clientX;
  const startW = parseFloat(colEl.style.width);
  const total = parseFloat(table.style.width);
  document.body.classList.add("resizing");
  const move = (ev) => {
    const w = Math.max(72, Math.min(720, startW + ev.clientX - startX));
    colEl.style.width = w + "px";
    table.style.width = total - startW + w + "px";
  };
  const up = () => {
    document.body.classList.remove("resizing");
    removeEventListener("pointermove", move);
    removeEventListener("pointerup", up);
    (S.widths[S.table] ||= {})[S.cols[i].name] = Math.round(parseFloat(colEl.style.width));
  };
  addEventListener("pointermove", move);
  addEventListener("pointerup", up);
}

// ---------- правка ячейки на месте ----------
function editCell(td, editable) {
  const n = Number(td.parentElement.dataset.row);
  const i = Number(td.dataset.c);
  const c = S.cols[i];
  const why = S.readonly
    ? "Студия в режиме только чтения: правка выключена."
    : !editable
      ? "У таблицы нет первичного ключа — правка только запросом." : S.pk.includes(c.name) ? "Ключ записи не меняется." : c.gen ? "Колонка вычисляется сама." : "";
  if (why) return toast(why, true);
  const was = raw(S.rows[n][i]);
  const k = kindOf(c.type);
  // «да/нет», JSON и длинный текст правятся в панели записи: там правка проходит шаг проверки, а не пишется от одного нажатия
  if (k === "bool" || k === "json" || (was || "").length > 120 || (was || "").includes("\n")) return openSheet(n);
  const before = td.innerHTML;
  td.classList.add("editing");
  td.innerHTML = `<input class="cell-edit" value="${html(was ?? "")}" ${k === "int" || k === "num" ? 'inputmode="decimal"' : ""} autocomplete="off" spellcheck="false" />`;
  const input = td.firstElementChild;
  input.focus();
  input.select?.();
  let done = false;
  const finish = async (save) => {
    if (done) return;
    done = true;
    const now = input.value;
    td.classList.remove("editing");
    td.innerHTML = before;
    // пустое поле у пустой ячейки — не правка: «пусто» не превращается в пустую строку от нажатия Enter
    if (!save || now === (was ?? "")) return td.focus({ preventScroll: true });
    await saveCell(n, i, now);
  };
  input.addEventListener("keydown", (e) => {
    e.stopPropagation();
    if (e.key === "Enter") finish(true);
    else if (e.key === "Escape") finish(false);
  });
  input.addEventListener("blur", () => finish(false));
}
// Правка одной ячейки пишется сразу, без шага проверки: её видно в сетке, и её возвращает кнопка «Отменить».
async function saveCell(n, i, now) {
  const c = S.cols[i];
  const row = S.rows[n];
  const was = raw(row[i]);
  const { table, cols, pk } = S;
  const key = rowKey(cols, pk, row);
  let sql;
  try {
    sql = updateSQL({ table, cols, pk, row, list: [{ col: c, was, now }] });
  } catch (e) {
    return toast(sentence(e.message), true);
  }
  try {
    if (affected(await runSQL(sql)) !== 1) throw new Error("Запись за это время изменили или удалили. Обновите таблицу.");
  } catch (e) {
    return toast(`Не записано. ${why(e)}`, true);
  }
  if (S.table !== table || S.tab !== "rows" || S.section !== "data") return toast(`Сохранено: ${c.name}`);
  await loadRows();
  if (S.table !== table) return;
  const at = findByKey(S.cols, S.pk, S.rows, key);
  if (at >= 0) $(`#grid tr[data-row="${at}"] td[data-c="${i}"]`)?.focus({ preventScroll: true });
  toast(`Сохранено: ${c.name}`, false, at >= 0 ? undoAction(table, cols, pk, S.rows[at], c, i, was) : null);
}
// «Отменить» помнит запись по ключу и собирает запрос сразу, пока строка на экране: смена страницы, сортировки
// или таблицы не может направить его в другую запись. Условие сверяется с тем, что сейчас в базе.
function undoAction(table, cols, pk, row, c, i, was) {
  let sql;
  try {
    sql = updateSQL({ table, cols, pk, row, list: [{ col: c, was: raw(row[i]), now: was }] });
  } catch {
    return null;
  }
  return {
    label: "Отменить",
    run: async () => {
      try {
        if (affected(await runSQL(sql)) !== 1) throw new Error("Запись с тех пор изменили или удалили: прежнее значение не возвращено.");
      } catch (e) {
        return toast(`Не отменено. ${why(e)}`, true);
      }
      if (S.table === table && S.tab === "rows" && S.section === "data") await loadRows();
      toast("Прежнее значение возвращено");
    },
  };
}
function confirmDeleteSelected() {
  const rows = [...S.sel].sort((a, b) => a - b).map((n) => S.rows[n]);
  const count = rows.length;
  let sql;
  try {
    sql = deleteSQL({ table: S.table, cols: S.cols, pk: S.pk, rows });
  } catch (e) {
    return toast(sentence(e.message), true);
  }
  confirmSQL({
    title: `Удалить ${plural(count, ["строку", "строки", "строк"])}?`,
    sub: "таблица " + S.table,
    sql,
    note: "Выбранные записи будут удалены из базы насовсем. Вернуть их можно только из копии.",
    danger: true,
    action: "Удалить выбранные",
    done: async (res) => {
      const gone = affected(res);
      if (gone === count) toast(`Удалено: ${plural(gone, ["строка", "строки", "строк"])}`);
      else toast(`Удалено ${number(gone)} из ${number(count)}: остальных записей в базе уже не было.`, true);
      closeSheet();
      await loadRows();
    },
  });
}
function renderXray() {
  const box = $("#xray");
  if (!box) return;
  if (!S.xray) {
    box.innerHTML = "";
    return;
  }
  const sql = viewSQL(view$());
  box.innerHTML = `<section class="xray" aria-label="Запрос текущего вида">
    <div class="xray-head"><span>Этим запросом получены строки ниже</span>
      <div class="xray-actions">
        <button class="btn ghost" type="button" id="xray-copy">${ico("copy", "sm")}Скопировать</button>
        <button class="btn ghost" type="button" id="xray-open">${ico("terminal-2", "sm")}Открыть в запросе</button>
      </div></div>
    <pre class="code">${sqlHTML(sql)}</pre></section>`;
  $("#xray-copy").addEventListener("click", () => copyText(sql, "Запрос скопирован"));
  $("#xray-open").addEventListener("click", () => {
    S.queryText = sql;
    sessionStorage.setItem("studio.query", sql);
    location.hash = "#/query";
  });
}

// ---------- панель записи: просмотр и правка ----------
function openSheet(n) {
  S.selected = n;
  S.edits = {};
  S.confirm = false;
  $$("#grid tbody tr").forEach((tr) => tr.setAttribute("aria-selected", Number(tr.dataset.row) === n));
  sheet.hidden = false;
  app.classList.add("sheet-open");
  renderSheet();
  $(".sheet-head .btn", sheet)?.focus({ preventScroll: true });
}
function closeSheet() {
  if (sheet.hidden) return;
  const n = S.selected;
  S.selected = null;
  sheet.hidden = true;
  app.classList.remove("sheet-open");
  $$("#grid tbody tr").forEach((tr) => tr.setAttribute("aria-selected", "false"));
  $(`#grid tbody tr[data-row="${n}"]`)?.focus({ preventScroll: true });
}
const rowTitle = (row) => (S.pk.length ? `Запись ${S.pk.map((k) => row[S.cols.findIndex((c) => c.name === k)]).join(" / ")}` : `Строка ${(S.page - 1) * S.per + S.selected + 1}`);
function currentValue(i) {
  const col = S.cols[i];
  return col.name in S.edits ? S.edits[col.name] : raw(S.rows[S.selected][i]);
}
function changes() {
  const row = S.rows[S.selected];
  return S.cols
    .map((c, i) => ({ col: c, was: raw(row[i]), now: c.name in S.edits ? S.edits[c.name] : raw(row[i]) }))
    .filter((x) => x.was !== x.now);
}
const sheetSQL = (list) => updateSQL({ table: S.table, cols: S.cols, pk: S.pk, row: S.rows[S.selected], list });
function renderSheet() {
  const row = S.rows[S.selected];
  if (!row) return closeSheet();
  const editable = S.pk.length > 0 && !S.readonly;
  const list = changes();
  const head = `<div class="sheet-head"><div><h2 class="sheet-title">${html(S.confirm ? "Проверьте правки" : rowTitle(row))}</h2>
    <p class="sheet-sub">${html(S.confirm ? rowTitle(row) + ", таблица " + S.table : "таблица " + S.table)}</p></div>
    <button class="btn icon ghost" type="button" id="sheet-close" aria-label="Закрыть запись">${ico("x")}</button></div>`;
  if (S.confirm) {
    let sql = "";
    let problem = "";
    try {
      sql = sheetSQL(list);
    } catch (e) {
      problem = sentence(e.message);
    }
    sheet.innerHTML = `${head}<div class="sheet-body">
      ${problem ? `<div class="notice danger" role="alert">${ico("alert-circle")}<span>${html(problem)}</span></div>` : ""}
      <dl class="diff">${list
        .map((x) => `<div><dt>${html(x.col.name)}</dt><dd><span class="was">${x.was === null ? "пусто" : html(x.was) || "пустая строка"}</span><span>${x.now === null ? "пусто" : html(x.now) || "пустая строка"}</span></dd></div>`)
        .join("")}</dl>
      <div class="notice">${ico("info-circle")}<span>Запись изменится в базе сразу. Вернуть прежнее значение можно только новой правкой.</span></div>
      ${sql ? `<pre class="code" style="padding:0">${sqlHTML(sql)}</pre>` : ""}
      </div><div class="sheet-foot">
      <button class="btn primary" type="button" id="write" ${problem ? "disabled" : ""}>${ico("check", "sm")}Записать в базу</button>
      <button class="btn" type="button" id="back">Назад</button></div>`;
    $("#back").addEventListener("click", () => {
      S.confirm = false;
      renderSheet();
    });
    $("#write").addEventListener("click", () => writeRow(sql));
  } else {
    const fields = S.cols
      .map((c, i) => {
        const k = kindOf(c.type);
        const v = currentValue(i);
        const isPk = S.pk.includes(c.name);
        const ro = !editable || isPk || c.gen;
        const changed = v !== raw(row[i]);
        const id = `f-${i}`;
        let control;
        if (v === null && !ro) control = `<input class="input" id="${id}" value="пусто" readonly data-null />`;
        else if (k === "bool" && !ro)
          control = `<select class="input" id="${id}" data-col="${i}"><option value="true" ${v === "true" ? "selected" : ""}>да</option><option value="false" ${v === "false" ? "selected" : ""}>нет</option></select>`;
        else if (!ro && (k === "json" || (k === "text" && ((v || "").length > 44 || (v || "").includes("\n")))))
          control = `<textarea class="input" id="${id}" data-col="${i}" rows="${k === "json" ? 4 : 3}" spellcheck="false">${html(v ?? "")}</textarea>`;
        else control = `<input class="input" id="${id}" data-col="${i}" value="${html(v ?? "пусто")}" ${ro ? "readonly" : ""} ${k === "int" || k === "num" ? 'inputmode="decimal"' : ""} autocomplete="off" spellcheck="false" />`;
        const nullBtn =
          !ro && c.nullable
            ? `<button class="btn icon" type="button" data-null-toggle="${i}" aria-label="${v === null ? "Задать значение" : "Сделать пустым"}" title="${v === null ? "Задать значение" : "Сделать пустым"}">${ico(v === null ? "pencil" : "minus", "sm")}</button>`
            : "";
        return `<div class="f ${changed ? "changed" : ""}"><label class="f-label" for="${id}">${isPk ? ico("key", "sm") : ""}<span>${html(c.name)}</span><span class="type">${html(shortType(c.type))}</span></label>
          <div class="f-row">${control}${nullBtn}</div>${isPk && editable ? '<span class="f-note">Ключ записи не меняется.</span>' : ""}${changed ? '<span class="f-note">Изменено, ещё не записано.</span>' : ""}</div>`;
      })
      .join("");
    sheet.innerHTML = `${head}<div class="sheet-body">
      ${editable ? "" : `<div class="notice">${ico(S.readonly ? "lock" : "info-circle")}<span>${S.readonly ? "Студия запущена в режиме только чтения: запись здесь только просматривается." : "У таблицы нет первичного ключа, поэтому править строку здесь нельзя. Изменить её можно в разделе «Запрос»."}</span></div>`}
      ${fields}</div>
      ${editable ? `<div class="sheet-foot"><button class="btn primary" type="button" id="save" ${list.length ? "" : "disabled"}>${list.length ? "Проверить и сохранить" : "Правок нет"}</button>
      <button class="btn" type="button" id="reset" ${list.length ? "" : "disabled"}>Сбросить</button>
      <button class="btn icon danger" type="button" id="row-del" aria-label="Удалить запись" title="Удалить запись">${ico("trash", "sm")}</button></div>` : ""}`;
    $$("[data-col]", sheet).forEach((el) =>
      el.addEventListener("input", () => {
        const c = S.cols[Number(el.dataset.col)];
        S.edits[c.name] = el.value;
        const dirty = changes().length > 0;
        el.closest(".f").classList.toggle("changed", el.value !== raw(row[Number(el.dataset.col)]));
        const save = $("#save");
        save.disabled = !dirty;
        save.textContent = dirty ? "Проверить и сохранить" : "Правок нет";
        $("#reset").disabled = !dirty;
      }),
    );
    $$("[data-null-toggle]", sheet).forEach((b) =>
      b.addEventListener("click", () => {
        const i = Number(b.dataset.nullToggle);
        const c = S.cols[i];
        S.edits[c.name] = currentValue(i) === null ? (raw(row[i]) ?? (kindOf(c.type) === "bool" ? "false" : "")) : null;
        renderSheet();
      }),
    );
    $("#save")?.addEventListener("click", () => {
      S.confirm = true;
      renderSheet();
    });
    $("#reset")?.addEventListener("click", () => {
      S.edits = {};
      renderSheet();
    });
    $("#row-del")?.addEventListener("click", () => confirmDelete(S.selected));
  }
  $("#sheet-close").addEventListener("click", closeSheet);
}
async function writeRow(sql) {
  const btn = $("#write");
  btn.disabled = true;
  btn.lastChild.textContent = "Записываю…";
  const table = S.table;
  const key = rowKey(S.cols, S.pk, S.rows[S.selected]);
  try {
    if (affected(await runSQL(sql)) !== 1) throw new Error("Запись за это время изменили или удалили. Обновите таблицу и повторите правку.");
  } catch (e) {
    toast(`Не записано. ${why(e)}`, true);
    if (btn.isConnected) {
      btn.disabled = false;
      btn.lastChild.textContent = "Записать в базу";
    }
    return;
  }
  toast("Запись сохранена");
  if (S.table !== table) return;
  S.edits = {};
  S.confirm = false;
  await loadRows();
  if (S.table !== table) return;
  const n = findByKey(S.cols, S.pk, S.rows, key);
  if (n >= 0) openSheet(n);
  else closeSheet();
}

// ---------- общая панель и шаг «проверьте запрос» ----------
function panel(title, sub, body, foot = "") {
  S.selected = null;
  S.confirm = false;
  $$("#grid tbody tr").forEach((tr) => tr.setAttribute("aria-selected", "false"));
  sheet.hidden = false;
  app.classList.add("sheet-open");
  sheet.innerHTML = `<div class="sheet-head"><div><h2 class="sheet-title">${html(title)}</h2><p class="sheet-sub">${html(sub)}</p></div>
    <button class="btn icon ghost" type="button" id="sheet-close" aria-label="Закрыть панель">${ico("x")}</button></div>
    <div class="sheet-body">${body}</div>${foot ? `<div class="sheet-foot">${foot}</div>` : ""}`;
  $("#sheet-close").addEventListener("click", closeSheet);
  $(".sheet-body .input:not([readonly])", sheet)?.focus({ preventScroll: true });
}
async function copyText(text, done) {
  try {
    await navigator.clipboard.writeText(text);
    toast(done);
  } catch {
    toast("Браузер не дал скопировать. Выделите текст вручную.", true);
  }
}
// Любое изменение, кроме правки и добавления строки, идёт через этот шаг: человек видит запрос до выполнения.
function confirmSQL({ title, sub, sql, note, danger = false, schema = false, action, back, done }) {
  panel(
    title,
    sub,
    `<div class="notice ${danger ? "danger" : ""}" ${danger ? 'role="alert"' : ""}>${ico(danger ? "alert-triangle" : "info-circle")}<span>${html(note)}</span></div>
     ${
       schema
         ? `<div class="notice">${ico("info-circle")}<span>Устройство базы изменится мимо миграций. Сохраните этот запрос новым файлом в папке миграций проекта и отметьте его выполненным: <b>duckbase migrate --dir &lt;папка&gt; --baseline &lt;имя файла без .sql&gt;</b>. Иначе миграции выполнят его второй раз, а база, собранная из них заново, получится другой.</span></div>`
         : ""
     }
     <pre class="code" style="padding:0">${sqlHTML(sql)}</pre>
     <div><button class="btn ghost" type="button" id="sql-copy">${ico("copy", "sm")}Скопировать запрос</button></div>`,
    `<button class="btn ${danger ? "danger" : "primary"}" type="button" id="sql-do">${ico(danger ? "trash" : "check", "sm")}<span>${html(action)}</span></button>
     <button class="btn" type="button" id="sql-back">Назад</button>`,
  );
  $("#sql-copy").addEventListener("click", () => copyText(sql, "Запрос скопирован"));
  $("#sql-back").addEventListener("click", back || closeSheet);
  $("#sql-do").addEventListener("click", async () => {
    const btn = $("#sql-do");
    btn.disabled = true;
    let res;
    try {
      res = await runSQL(sql);
    } catch (e) {
      toast(`Не выполнено. ${why(e)}`, true);
      if (btn.isConnected) btn.disabled = false;
      return;
    }
    // запрос уже выполнен: сбой при обновлении экрана не должен выглядеть как «не выполнено» и звать нажать ещё раз
    try {
      await done(res);
    } catch (e) {
      closeSheet();
      toast(`Запрос выполнен, но экран не обновился. ${why(e)}`, true);
    }
  });
}
const typeOptions = (selected = "text") => TYPES.map(([t, label]) => `<option value="${t}" ${t === selected ? "selected" : ""}>${label} (${t})</option>`).join("");
// Запрос из формы: ошибка в поле показывается сообщением, а не уходит в базу.
function built(make) {
  try {
    return make();
  } catch (e) {
    toast(sentence(e.message), true);
    return null;
  }
}
async function schemaChanged(message, table = S.table, tab = "structure") {
  toast(message);
  closeSheet();
  S.cols = [];
  S.table = null;
  await loadSide();
  const target = `#/data/${enc(table)}${tab === "rows" ? "" : "/" + tab}`;
  if (location.hash === target) route();
  else location.hash = target;
}

// ---------- строки: добавить и удалить ----------
function openInsert() {
  const fields = S.cols
    .map((c, i) => {
      const k = kindOf(c.type);
      if (c.gen) return "";
      const hasDef = c.def || c.auto;
      const hint = c.auto ? "Пусто — номер подставится сам." : c.def ? "Пусто — подставится значение по умолчанию." : c.nullable ? "Можно оставить пустым." : "Обязательное поле.";
      const id = `n-${i}`;
      const control =
        k === "bool"
          ? `<select class="input" id="${id}" data-new="${i}"><option value="">${hasDef ? "по умолчанию" : c.nullable ? "пусто" : "выберите"}</option><option value="true">да</option><option value="false">нет</option></select>`
          : k === "json"
            ? `<textarea class="input" id="${id}" data-new="${i}" rows="3" spellcheck="false"></textarea>`
            : `<input class="input" id="${id}" data-new="${i}" ${k === "int" || k === "num" ? 'inputmode="decimal"' : ""} autocomplete="off" spellcheck="false" />`;
      return `<div class="f"><label class="f-label" for="${id}">${S.pk.includes(c.name) ? ico("key", "sm") : ""}<span>${html(c.name)}</span><span class="type">${html(shortType(c.type))}</span></label>${control}<span class="f-note">${hint}</span></div>`;
    })
    .join("");
  panel("Новая строка", "таблица " + S.table, fields, `<button class="btn primary" type="button" id="ins">${ico("plus", "sm")}<span>Добавить строку</span></button><button class="btn" type="button" id="ins-cancel">Отмена</button>`);
  $("#ins-cancel").addEventListener("click", closeSheet);
  $("#ins").addEventListener("click", async () => {
    const table = S.table;
    const entries = $$("[data-new]", sheet).map((el) => ({ col: S.cols[Number(el.dataset.new)], value: el.value }));
    const sql = built(() => insertSQL({ table, entries }));
    if (!sql) return;
    const btn = $("#ins");
    btn.disabled = true;
    try {
      await runSQL(sql);
    } catch (e) {
      toast(`Не добавлено. ${why(e)}`, true);
      if (btn.isConnected) btn.disabled = false;
      return;
    }
    toast("Строка добавлена");
    closeSheet();
    if (S.table === table && S.tab === "rows") await loadRows();
  });
}
function confirmDelete(n) {
  const row = S.rows[n];
  const { table, cols, pk } = S;
  const key = rowKey(cols, pk, row);
  S.selected = n;
  const title = rowTitle(row);
  const sql = built(() => deleteSQL({ table, cols, pk, rows: [row] }));
  if (!sql) return;
  confirmSQL({
    title: "Удалить запись?",
    sub: `${title}, таблица ${table}`,
    sql,
    note: "Запись будет удалена из базы насовсем. Вернуть её можно только из копии.",
    danger: true,
    action: "Удалить запись",
    back: () => {
      // запись ищется заново по ключу: пока шла проверка, строки могли перезагрузиться
      const at = S.table === table ? findByKey(S.cols, S.pk, S.rows, key) : -1;
      if (at >= 0) openSheet(at);
      else closeSheet();
    },
    done: async (res) => {
      if (affected(res) === 1) toast("Запись удалена");
      else toast("Запись не удалена: её уже изменили или удалили.", true);
      closeSheet();
      if (S.table === table && S.tab === "rows") await loadRows();
    },
  });
}

// ---------- устройство таблицы: колонки и имя ----------
function paneStructure() {
  const heads = ["Колонка", "Тип", "Можно пусто", "По умолчанию", "Комментарий"];
  const kinds = ["text", "text", "bool", "text", "text"];
  $("#pane").innerHTML = `
    <div class="toolbar">
      <button class="btn" type="button" id="col-add">${ico("column-insert-right", "sm")}Добавить колонку</button>
      <button class="btn" type="button" id="tbl-rename">${ico("pencil", "sm")}Переименовать таблицу</button>
    </div>
    <div class="grid-wrap" style="margin-bottom:12px"><table class="grid cards"><thead><tr>${heads.map((h) => `<th scope="col"><span class="th-btn">${h}</span></th>`).join("")}</tr></thead><tbody>${S.cols
      .map((c, n) => `<tr tabindex="0" data-col-row="${n}">${[c.name, c.type, c.nullable, c.def ?? (c.auto ? "автонумерация" : c.gen ? "вычисляется" : null), c.comment].map((v, i) => `<td data-label="${heads[i]}">${i === 0 && S.pk.includes(c.name) ? ico("key", "sm") + " " : ""}${cell(v, kinds[i])}</td>`).join("")}</tr>`)
      .join("")}</tbody></table></div>
    <p class="lead" style="margin:0 32px 24px">${S.readonly ? "Студия в режиме только чтения: устройство таблицы только просматривается." : "Нажмите на колонку, чтобы изменить её имя, обязательность или значение по умолчанию."}</p>`;
  $("#col-add").addEventListener("click", openColumnAdd);
  $("#tbl-rename").addEventListener("click", openTableRename);
  if (S.readonly) return;
  $$("[data-col-row]").forEach((tr) => {
    const open = () => openColumn(Number(tr.dataset.colRow));
    tr.addEventListener("click", open);
    tr.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        open();
      }
    });
  });
}
const yesNo = (id, yes, disabled = false) => `<select class="input" id="${id}" ${disabled ? "disabled" : ""}><option value="yes" ${yes ? "selected" : ""}>да</option><option value="no" ${yes ? "" : "selected"}>нет</option></select>`;
function openColumn(n) {
  const c = S.cols[n];
  const isPk = S.pk.includes(c.name);
  panel(
    `Колонка ${c.name}`,
    "таблица " + S.table,
    `<div class="f"><label class="f-label" for="c-name"><span>Имя</span></label><input class="input" id="c-name" value="${html(c.name)}" autocomplete="off" spellcheck="false" /><span class="f-note">${NAME_HINT}</span></div>
     <div class="f"><label class="f-label" for="c-type"><span>Тип</span></label><input class="input" id="c-type" value="${html(c.type)}" readonly /><span class="f-note">Тип меняется запросом в разделе «Запрос»: при смене типа данные могут не подойти.</span></div>
     <div class="f"><label class="f-label" for="c-null"><span>Можно оставить пустым</span></label>${yesNo("c-null", c.nullable, isPk)}${isPk ? '<span class="f-note">Ключ записи пустым не бывает.</span>' : ""}</div>
     <div class="f"><label class="f-label" for="c-def"><span>Значение по умолчанию</span></label><input class="input" id="c-def" value="${html(c.def ?? "")}" autocomplete="off" spellcheck="false" /><span class="f-note">Значение или выражение: now(), true, 0. Пусто — без значения по умолчанию.</span></div>`,
    `<button class="btn primary" type="button" id="c-save">Проверить и сохранить</button>
     <button class="btn icon danger" type="button" id="c-drop" aria-label="Удалить колонку" title="${isPk ? "Ключ записи удалить нельзя" : "Удалить колонку"}" ${isPk ? "disabled" : ""}>${ico("trash", "sm")}</button>`,
  );
  $("#c-save").addEventListener("click", () => {
    const name = $("#c-name").value.trim();
    const nullable = $("#c-null").value === "yes";
    const def = $("#c-def").value.trim();
    if (name !== c.name && S.cols.some((x) => x.name === name)) return toast(`Колонка «${name}» в таблице уже есть.`, true);
    let sql;
    try {
      sql = alterColumnSQL({ table: S.table, col: c, name, nullable, def });
    } catch (e) {
      return toast(sentence(e.message), true);
    }
    if (!sql) return toast("Правок нет — менять нечего.", true);
    confirmSQL({
      title: "Проверьте правки",
      sub: `колонка ${c.name}, таблица ${S.table}`,
      sql,
      note: "Колонка изменится в базе сразу. Если приложение обращается к ней по старому имени, оно начнёт получать ошибки.",
      schema: true,
      action: "Изменить колонку",
      back: () => openColumn(n),
      done: () => schemaChanged("Колонка изменена"),
    });
  });
  $("#c-drop").addEventListener("click", () =>
    confirmSQL({
      title: "Удалить колонку?",
      sub: `колонка ${c.name}, таблица ${S.table}`,
      sql: dropColumnSQL({ table: S.table, name: c.name }),
      note: `Колонка «${c.name}» и все значения в ней будут удалены насовсем. Вернуть их можно только из копии.`,
      danger: true,
      schema: true,
      action: "Удалить колонку",
      back: () => openColumn(n),
      done: () => schemaChanged("Колонка удалена"),
    }),
  );
}
function openColumnAdd() {
  panel(
    "Новая колонка",
    "таблица " + S.table,
    `<div class="f"><label class="f-label" for="a-name"><span>Имя</span></label><input class="input" id="a-name" autocomplete="off" spellcheck="false" /><span class="f-note">${NAME_HINT}</span></div>
     <div class="f"><label class="f-label" for="a-type"><span>Тип</span></label><select class="input" id="a-type">${typeOptions()}</select></div>
     <div class="f"><label class="f-label" for="a-null"><span>Можно оставить пустым</span></label>${yesNo("a-null", true)}<span class="f-note">Обязательной колонке в таблице со строками нужно значение по умолчанию.</span></div>
     <div class="f"><label class="f-label" for="a-def"><span>Значение по умолчанию</span></label><input class="input" id="a-def" autocomplete="off" spellcheck="false" /><span class="f-note">Значение или выражение: now(), true, 0. Можно оставить пустым.</span></div>`,
    `<button class="btn primary" type="button" id="a-save">Проверить и добавить</button><button class="btn" type="button" id="a-cancel">Отмена</button>`,
  );
  $("#a-cancel").addEventListener("click", closeSheet);
  $("#a-save").addEventListener("click", () => {
    const name = $("#a-name").value.trim();
    const type = $("#a-type").value;
    const def = $("#a-def").value.trim();
    if (S.cols.some((c) => c.name === name)) return toast(`Колонка «${name}» в таблице уже есть.`, true);
    const sql = built(() => addColumnSQL({ table: S.table, name, type, nullable: $("#a-null").value !== "no", def }));
    if (!sql) return;
    confirmSQL({
      title: "Проверьте колонку",
      sub: `новая колонка ${name}, таблица ${S.table}`,
      sql,
      note: "Колонка появится в таблице сразу. У существующих строк в ней будет значение по умолчанию или пусто.",
      schema: true,
      action: "Добавить колонку",
      back: openColumnAdd,
      done: () => schemaChanged("Колонка добавлена"),
    });
  });
}
function openTableRename() {
  const old = S.table;
  panel(
    "Переименовать таблицу",
    "сейчас она называется " + old,
    `<div class="f"><label class="f-label" for="r-name"><span>Новое имя</span></label><input class="input" id="r-name" value="${html(old)}" autocomplete="off" spellcheck="false" /><span class="f-note">${NAME_HINT}</span></div>`,
    `<button class="btn primary" type="button" id="r-save">Проверить и переименовать</button><button class="btn" type="button" id="r-cancel">Отмена</button>`,
  );
  $("#r-cancel").addEventListener("click", closeSheet);
  $("#r-save").addEventListener("click", () => {
    const name = $("#r-name").value.trim();
    if (!NAME_RE.test(name)) return toast(NAME_HINT, true);
    if (name === old) return toast("Имя то же самое — менять нечего.", true);
    if (S.tables.includes(name)) return toast(`Таблица «${name}» уже есть.`, true);
    confirmSQL({
      title: "Проверьте новое имя",
      sub: `${old} станет ${name}`,
      sql: renameTableSQL({ old, name }),
      note: "Таблица сменит имя сразу. Приложение, которое обращается к ней по старому имени, начнёт получать ошибки.",
      schema: true,
      action: "Переименовать",
      back: openTableRename,
      done: () => schemaChanged("Таблица переименована", name),
    });
  });
}

// ---------- новая таблица ----------
function openTableNew() {
  setDrawer(false);
  const colRow = () =>
    `<div class="col-row"><input class="input" data-nc="name" placeholder="имя колонки" aria-label="Имя колонки" autocomplete="off" spellcheck="false" />
      <select class="input" data-nc="type" aria-label="Тип колонки">${typeOptions()}</select>
      <label class="check"><input type="checkbox" data-nc="req" /><span>обязательная</span></label></div>`;
  panel(
    "Новая таблица",
    "в базе " + (S.conn?.current_database || "проекта"),
    `<div class="f"><label class="f-label" for="t-name"><span>Имя таблицы</span></label><input class="input" id="t-name" autocomplete="off" spellcheck="false" /><span class="f-note">${NAME_HINT}</span></div>
     <label class="check"><input type="checkbox" id="t-id" checked /><span>Колонка id с автонумерацией — ключ записи. Без неё строки нельзя править из студии.</span></label>
     <label class="check"><input type="checkbox" id="t-created" checked /><span>Колонка created_at — время создания строки, ставится само.</span></label>
     <div class="f"><span class="f-label"><span>Свои колонки</span></span><div id="t-cols">${colRow()}</div>
       <div><button class="btn ghost" type="button" id="t-more">${ico("plus", "sm")}Ещё колонка</button></div></div>`,
    `<button class="btn primary" type="button" id="t-save">Проверить и создать</button><button class="btn" type="button" id="t-cancel">Отмена</button>`,
  );
  $("#t-more").addEventListener("click", () => $("#t-cols").insertAdjacentHTML("beforeend", colRow()));
  $("#t-cancel").addEventListener("click", closeSheet);
  $("#t-save").addEventListener("click", () => {
    const name = $("#t-name").value.trim();
    if (!NAME_RE.test(name)) return toast(NAME_HINT, true);
    if (S.tables.includes(name)) return toast(`Таблица «${name}» уже есть.`, true);
    const columns = $$(".col-row", sheet).map((row) => ({
      name: $('[data-nc="name"]', row).value,
      type: $('[data-nc="type"]', row).value,
      required: $('[data-nc="req"]', row).checked,
    }));
    const sql = built(() => createTableSQL({ name, withId: $("#t-id").checked, withCreated: $("#t-created").checked, columns }));
    if (!sql) return;
    confirmSQL({
      title: "Проверьте таблицу",
      sub: "новая таблица " + name,
      sql,
      note: "Таблица появится в базе сразу, пустая. Приложение увидит её, когда его научат с ней работать.",
      schema: true,
      action: "Создать таблицу",
      back: openTableNew,
      done: () => schemaChanged("Таблица создана", name, "rows"),
    });
  });
}

// ---------- загрузка файлов ----------
function openUpload(buckets) {
  if (!buckets.length) return toast("Сначала создайте бакет командой duckbase bucket create.", true);
  const limit = S.project?.max_upload || 50 * 1024 * 1024;
  panel(
    "Загрузка файлов",
    "в бакет проекта",
    `<div class="f"><label class="f-label" for="u-bucket"><span>Бакет</span></label><select class="input" id="u-bucket">${buckets.map((b) => `<option value="${html(b.name)}" data-public="${b.public}">${html(b.name)} — ${b.public ? "открытый" : "закрытый"}</option>`).join("")}</select><span class="f-note" id="u-kind"></span></div>
     <div class="f"><label class="f-label" for="u-dir"><span>Папка внутри бакета</span></label><input class="input" id="u-dir" placeholder="например: teachers" autocomplete="off" spellcheck="false" /><span class="f-note">Можно оставить пустым — файлы лягут в корень бакета.</span></div>
     <div class="f"><label class="f-label" for="u-files"><span>Файлы</span></label><input class="input file" id="u-files" type="file" multiple /><span class="f-note">До ${bytes(limit)} каждый.</span></div>
     <label class="check"><input type="checkbox" id="u-replace" /><span>Заменять файлы с тем же именем. Прежний файл при замене пропадает.</span></label>
     <div id="u-warn"></div>
     <ul class="uploads" id="u-list" aria-live="polite"></ul>`,
    `<button class="btn primary" type="button" id="u-go" disabled>${ico("upload", "sm")}<span>Загрузить</span></button><button class="btn" type="button" id="u-cancel">Закрыть</button>`,
  );
  const kind = () => {
    const pub = $("#u-bucket").selectedOptions[0].dataset.public === "true";
    $("#u-kind").textContent = pub ? "Файл в открытом бакете сразу доступен всем, у кого есть ссылка." : "Файл в закрытом бакете открывается только по подписанной ссылке.";
  };
  kind();
  $("#u-bucket").addEventListener("change", kind);
  const files = $("#u-files");
  const list = $("#u-list");
  const draw = (status = {}) => {
    list.innerHTML = [...files.files]
      .map((f, i) => {
        const st = status[i];
        return `<li class="${st?.error ? "fail" : ""}">${ico(st?.ok ? "check" : st?.error ? "alert-circle" : "file", "sm")}<span class="u-name">${html(f.name)}</span><span class="u-meta">${st?.error ? html(st.error) : st?.ok ? "загружен" : st?.busy ? "загружается…" : bytes(f.size)}</span></li>`;
      })
      .join("");
  };
  // Замена файлов — в два нажатия: сначала студия называет, какие файлы пропадут, потом заменяет.
  let armed = null;
  const disarm = () => {
    armed = null;
    $("#u-warn").innerHTML = "";
    $("#u-go span").textContent = "Загрузить";
  };
  files.addEventListener("change", () => {
    draw();
    disarm();
    $("#u-go").disabled = !files.files.length;
  });
  for (const id of ["#u-bucket", "#u-dir", "#u-replace"]) $(id).addEventListener("input", disarm);
  $("#u-cancel").addEventListener("click", closeSheet);
  $("#u-go").addEventListener("click", async () => {
    const bucket = $("#u-bucket").value;
    const dir = $("#u-dir").value.trim().replace(/^\/+|\/+$/g, "");
    const replace = $("#u-replace").checked;
    const btn = $("#u-go");
    const prefix = dir ? dir + "/" : "";
    btn.disabled = true;
    if (replace) {
      let clash;
      try {
        const now = await api("/studio/files");
        const have = new Set((now.buckets.find((b) => b.name === bucket)?.files || []).map((f) => f.path));
        clash = [...files.files].map((f) => prefix + f.name).filter((p) => have.has(p));
      } catch (e) {
        btn.disabled = false;
        return toast(`Список файлов не получен, замена не начата. ${why(e)}`, true);
      }
      const sig = [bucket, ...clash].join("\n");
      if (clash.length && armed !== sig) {
        armed = sig;
        $("#u-warn").innerHTML = `<div class="notice danger" role="alert">${ico("alert-triangle")}<span>Будут заменены: ${html(clash.join(", "))}. Прежние файлы пропадут насовсем. Если всё верно, нажмите «Заменить и загрузить».</span></div>`;
        $("#u-go span").textContent = "Заменить и загрузить";
        btn.disabled = false;
        return;
      }
    }
    const status = {};
    let failed = 0;
    for (const [i, f] of [...files.files].entries()) {
      status[i] = { busy: true };
      draw(status);
      try {
        if (f.size > limit) throw new Error(`больше ${bytes(limit)}`);
        let res;
        try {
          res = await fetch(here(`/studio/upload?bucket=${enc(bucket)}&path=${enc(prefix + f.name)}${replace ? "&upsert=true" : ""}`), { method: "POST", body: f, headers: HEADERS });
        } catch {
          throw new Error("сервер студии не отвечает");
        }
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          const known = { "The resource already exists": "такой файл уже есть; отметьте «Заменять», чтобы заменить", "Bucket not found": "такого бакета нет" };
          throw new Error(known[data.error] || data.error || `код ответа ${res.status}`);
        }
        status[i] = { ok: true };
      } catch (e) {
        status[i] = { error: e.message };
        failed++;
      }
      if (list.isConnected) draw(status);
    }
    const done = files.files.length - failed;
    if (done) toast(`Загружено: ${plural(done, ["файл", "файла", "файлов"])}${failed ? `, не загружено: ${failed}` : ""}`, failed > 0);
    else toast("Ни один файл не загружен. Причина — рядом с именем файла.", true);
    // список обновляется, только если раздел «Файлы» ещё на экране: иначе он нарисовался бы поверх другого раздела
    if (done && S.section === "files") refreshFiles?.();
    if (btn.isConnected) {
      disarm();
      btn.disabled = false;
    }
  });
}
let refreshFiles = null;

// ---------- раздел «Запрос» ----------
async function openQuery() {
  closeSheet();
  renderTables();
  S.queryArmed = false;
  S.result = null;
  const who = S.conn ? `от роли «${S.conn.current_user}» в базе «${S.conn.current_database}»` : "в базе проекта";
  view.innerHTML = `
    <header class="head"><h1 class="title">Запрос</h1>
      <p class="summary">Запрос на языке SQL выполняется ${html(who)}. Запускается сочетанием Ctrl или ⌘ и Enter.${S.readonly ? " Студия в режиме только чтения: запись данных и схемы база отклонит, команды с побочным действием (блокировки, уведомления, обрыв сеансов) студия не выполняет, а несколько команд разом не выполняются." : ""}</p></header>
    <div class="query">
      <div>
        <label class="sr" for="editor">Текст запроса</label>
        <textarea class="input editor" id="editor" spellcheck="false" placeholder="select * from …">${html(S.queryText)}</textarea>
        <div id="q-warn"></div>
        <div class="query-bar">
          <button class="btn primary" type="button" id="run">${ico("player-play", "sm")}<span>Выполнить</span></button>
          <button class="btn" type="button" id="q-csv" hidden>${ico("download", "sm")}CSV</button>
          <button class="btn" type="button" id="q-json" hidden>${ico("download", "sm")}JSON</button>
          <span class="stats" id="q-stats" aria-live="polite"></span>
        </div>
      </div>
      <div class="history"><h2>Недавние запросы</h2><ul id="q-history"><li class="f-note">Пока пусто.</li></ul></div>
    </div>
    <div class="view result"><div class="grid-wrap" id="q-result">${stateBlock("Результат появится здесь", "Напишите запрос и нажмите «Выполнить». Запрос текущего вида таблицы можно взять кнопкой «Рентген» в разделе «Данные».")}</div></div>`;
  const editor = $("#editor");
  editor.addEventListener("input", () => {
    S.queryText = editor.value;
    sessionStorage.setItem("studio.query", editor.value);
    disarmQuery();
  });
  // выгрузка собирается из уже полученного ответа: запрос второй раз не выполняется
  $("#q-csv").addEventListener("click", () => S.result && download("запрос.csv", "text/csv;charset=utf-8", toCSV(S.result.columns, S.result.rows)));
  $("#q-json").addEventListener("click", () => S.result && download("запрос.json", "application/json", JSON.stringify(toObjects(S.result.columns, S.result.rows), null, 2)));
  editor.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      runQuery();
    }
  });
  $("#run").addEventListener("click", runQuery);
  loadHistory();
}
async function loadHistory() {
  try {
    const items = await api("/api/history");
    const seen = new Set();
    const list = [];
    for (const it of [...items].reverse()) {
      const q = (it.query || "").trim();
      if (!q || q.startsWith(INTERNAL.trim()) || seen.has(q)) continue;
      seen.add(q);
      list.push(q);
      if (list.length === 12) break;
    }
    const ul = $("#q-history");
    if (!ul || !list.length) return;
    ul.innerHTML = list.map((q, i) => `<li><button type="button" data-q="${i}" title="${html(q)}">${html(q.replace(/\s+/g, " "))}</button></li>`).join("");
    $$("button", ul).forEach((b) =>
      b.addEventListener("click", () => {
        const editor = $("#editor");
        editor.value = list[Number(b.dataset.q)];
        editor.dispatchEvent(new Event("input"));
        editor.focus();
      }),
    );
  } catch {
    /* история — удобство */
  }
}
function disarmQuery() {
  S.queryArmed = false;
  const warn = $("#q-warn");
  if (!warn) return;
  warn.innerHTML = "";
  $("#run span").textContent = "Выполнить";
}
const queryNotice = (text) => `<div class="notice danger" role="alert" style="margin-top:12px">${ico("alert-triangle")}<span>${html(text)}</span></div>`;
async function runQuery() {
  const sql = $("#editor").value.trim();
  const out = $("#q-result");
  if ($("#run").disabled) return;
  if (!sql) return toast("Запрос пустой — выполнять нечего.", true);
  const reads = isReadOnly(sql);
  if (!reads && !S.queryArmed) {
    S.queryArmed = true;
    S.armedAt = Date.now();
    $("#q-warn").innerHTML = queryNotice(
      "Студия пропускает без вопроса только одиночный запрос чтения. Этот запрос может изменить данные или устройство базы, и отменить его будет нельзя. Если всё верно, нажмите «Выполнить и изменить».",
    );
    $("#run span").textContent = "Выполнить и изменить";
    return;
  }
  // второе нажатие сразу за первым — это двойной щелчок или повтор клавиш, а не прочитанное предупреждение
  if (!reads && Date.now() - S.armedAt < 600) return;
  const btn = $("#run");
  btn.disabled = true;
  $("#q-stats").textContent = "выполняется…";
  out.innerHTML = skeleton(5, 6);
  S.result = null;
  $("#q-csv").hidden = $("#q-json").hidden = true;
  try {
    const res = await runSQL(sql);
    if (!out.isConnected) return;
    const rows = res.rows || [];
    const columns = res.columns || [];
    const counted = columns.length === 1 && columns[0] === "Rows Affected" && rows.length === 1;
    const shown = rows.slice(0, 500);
    const kinds = columns.map((_, i) => guessKind(rows.find((r) => r[i] !== null)?.[i]));
    out.innerHTML = counted
      ? stateBlock("Запрос выполнен", `Затронуто: ${plural(affected(res), ["строка", "строки", "строк"])}.`)
      : shown.length
        ? `<table class="grid static cards"><thead><tr>${columns.map((c, i) => `<th scope="col" class="${kinds[i] === "int" || kinds[i] === "num" ? "num" : ""}"><span class="th-btn">${html(c)}</span></th>`).join("")}</tr></thead><tbody>${shown
            .map((r) => `<tr>${r.map((v, i) => `<td class="${kinds[i] === "int" || kinds[i] === "num" ? "num" : ""}" data-label="${html(columns[i])}">${cell(v, kinds[i])}</td>`).join("")}</tr>`)
            .join("")}</tbody></table>`
        : stateBlock("Запрос выполнен", "Строк в ответе нет.");
    const ms = res.stats?.query_duration_ms;
    $("#q-stats").textContent = counted
      ? ""
      : `${plural(rows.length, ["строка", "строки", "строк"])}${ms !== undefined ? `, ${number(ms)} мс` : ""}${rows.length > shown.length ? ", показаны первые 500" : ""}`;
    if (!counted && rows.length) {
      S.result = { columns, rows };
      $("#q-csv").hidden = $("#q-json").hidden = false;
    }
  } catch (e) {
    if (!out.isConnected) return;
    out.innerHTML = stateBlock("Запрос не выполнен", why(e), "", true);
    $("#q-stats").textContent = "";
  } finally {
    if (btn.isConnected) btn.disabled = false;
    if (!reads) {
      // запрос мог изменить устройство таблиц и число строк: всё, что студия помнит о базе, перечитывается
      disarmQuery();
      S.cols = [];
      S.table = null;
      loadSide().catch(() => {});
    }
    loadHistory();
  }
}

// ---------- раздел «Файлы» ----------
async function openFiles(keepSheet = false) {
  if (!keepSheet) closeSheet();
  refreshFiles = () => openFiles(true);
  renderTables();
  view.innerHTML = `<header class="head"><h1 class="title">Файлы</h1><p class="summary" id="files-sum">&nbsp;</p></header>
    <div class="toolbar"><label class="field"><span class="sr">Найти файл</span>${ico("search", "sm")}<input class="input" id="file-filter" type="search" placeholder="Найти файл" autocomplete="off" /></label><span class="spacer"></span>
      <button class="btn" type="button" id="upload-btn" disabled>${ico("upload", "sm")}Загрузить файлы</button></div>
    <div class="scroll" id="files">${skeleton(3, 6)}</div>`;
  let data;
  try {
    data = await api("/studio/files");
  } catch (e) {
    if ($("#files")) $("#files").innerHTML = stateBlock("Файлы не показать", why(e), "", true);
    return;
  }
  if (S.section !== "files" || !$("#files")) return; // пока шёл ответ, открыли другой раздел
  const noSite = !S.project?.public_url;
  const all = data.buckets.flatMap((b) => b.files);
  const up = $("#upload-btn");
  up.disabled = false;
  up.addEventListener("click", () => openUpload(data.buckets));
  $("#files-sum").textContent = `${plural(data.buckets.length, ["бакет", "бакета", "бакетов"])}, ${plural(all.length, ["файл", "файла", "файлов"])}, ${bytes(all.reduce((s, f) => s + f.size, 0))}. Открытые файлы доступны по ссылке всем, закрытые — только по подписанной ссылке.`;
  const draw = () => {
    const q = $("#file-filter").value.trim().toLowerCase();
    const blocks = data.buckets
      .map((b) => {
        const files = b.files.filter((f) => f.path.toLowerCase().includes(q));
        if (q && !files.length) return "";
        const rows = files
          .map((f) => {
            const cut = f.path.lastIndexOf("/") + 1;
            const url = b.public && !noSite ? `${S.project.public_url}/storage/v1/object/public/${enc(b.name)}/${f.path.split("/").map(enc).join("/")}` : "";
            return `<tr><td data-label="Файл"><span class="path-dir">${html(f.path.slice(0, cut))}</span>${html(f.path.slice(cut))}</td>
              <td class="num" data-label="Размер">${bytes(f.size)}</td><td data-label="Изменён">${html(localTime(f.mtime * 1000))}</td>
              <td class="num" data-label="Ссылка">${url ? `<button class="btn ghost" type="button" data-url="${html(url)}" title="Скопировать ссылку">${ico("link", "sm")}<span class="link-text">Скопировать ссылку</span></button>` : `<span class="cell-null">${b.public ? "адрес сайта не задан" : "только по подписи"}</span>`}</td></tr>`;
          })
          .join("");
        return `<section class="block"><div class="block-head">${ico(b.public ? "world" : "lock")}<h2>${html(b.name)}</h2>
          <span class="tag">${b.public ? "открытый" : "закрытый"}</span><span class="spacer"></span>
          <span class="meta">${plural(b.files.length, ["файл", "файла", "файлов"])}, ${bytes(b.files.reduce((s, f) => s + f.size, 0))}</span></div>
          ${files.length ? `<div class="grid-wrap"><table class="grid static cards files"><colgroup><col /><col class="c-size" /><col class="c-time" /><col class="c-link" /></colgroup><thead><tr><th scope="col"><span class="th-btn">Файл</span></th><th scope="col" class="num"><span class="th-btn">Размер</span></th><th scope="col"><span class="th-btn">Изменён</span></th><th scope="col" class="num"><span class="th-btn">Ссылка</span></th></tr></thead><tbody>${rows}</tbody></table></div>` : '<p class="lead">В бакете пока нет файлов.</p>'}</section>`;
      })
      .join("");
    $("#files").innerHTML = blocks || stateBlock(data.buckets.length ? "Ничего не нашлось" : "Бакетов пока нет", data.buckets.length ? "Файла с таким именем нет ни в одном бакете." : "Бакет создаёт команда duckbase bucket create.");
    $$("[data-url]", view).forEach((b) =>
      b.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(b.dataset.url);
          toast("Ссылка скопирована");
        } catch {
          toast("Браузер не дал скопировать ссылку.", true);
        }
      }),
    );
  };
  $("#file-filter").addEventListener("input", draw);
  draw();
}

// ---------- раздел «Состояние» ----------
async function openStatus() {
  closeSheet();
  renderTables();
  view.innerHTML = `<header class="head"><h1 class="title">Состояние</h1><p class="summary" id="st-sum">Проверяю проект…</p></header>
    <div class="scroll" id="status"><div class="block">${skeleton(2, 6)}</div></div>`;
  let data;
  try {
    data = await api("/studio/status");
  } catch (e) {
    if (!$("#status")) return;
    $("#st-sum").textContent = "";
    $("#status").innerHTML = stateBlock("Состояние не показать", why(e), "", true);
    return;
  }
  if (S.section !== "status" || !$("#status")) return; // пока шёл ответ, открыли другой раздел
  const fails = data.checks.filter((c) => c.level === "fail").length;
  const warns = data.checks.filter((c) => c.level === "warn").length;
  // «последняя копия» — последняя, которую можно прочитать: повреждённая за копию не считается
  const day = (b) => dateText(b.date) || b.date;
  const last = data.backups.find((b) => !b.broken);
  $("#st-sum").textContent =
    (fails ? `${plural(fails, ["ошибка", "ошибки", "ошибок"])}` : "Ошибок нет") + (warns ? `, ${plural(warns, ["предупреждение", "предупреждения", "предупреждений"])}` : "") + ". " +
    (last ? `Последняя копия — ${day(last)}.` : data.backups.length ? "Исправных копий нет." : "Копий пока нет.");
  const rank = { fail: 0, warn: 1, ok: 2 };
  const icon = { fail: "alert-circle", warn: "alert-triangle", ok: "check" };
  const word = { fail: "Ошибка", warn: "Предупреждение", ok: "В порядке" };
  const checks = [...data.checks].sort((a, b) => rank[a.level] - rank[b.level]);
  const rows = data.backups
    .map((b) => {
      const counts = b.counts && typeof b.counts === "object" ? b.counts : {};
      const total = Object.values(counts).reduce((s, n) => s + (Number(n) || 0), 0);
      const made = b.created_at ? timeText(b.created_at, "timestamptz") : null;
      return `<tr><td data-label="Дата">${html(day(b))}</td>
        <td data-label="Создана">${made ? html(made) : '<span class="cell-null">неизвестно</span>'}</td>
        <td class="num" data-label="Размер">${bytes(b.size)}</td>
        <td class="num" data-label="Строк">${b.broken ? '<span class="cell-null">описание копии не читается</span>' : `${number(total)} в ${plural(Object.keys(counts).length, ["таблице", "таблицах", "таблицах"])}`}</td>
        <td class="num" data-label="Файлов">${b.broken ? "" : number(Number(b.files) || 0)}</td></tr>`;
    })
    .join("");
  $("#status").innerHTML = `
    <section class="block"><div class="block-head"><h2>Проверки</h2><span class="spacer"></span>
      <button class="btn" type="button" id="recheck">${ico("refresh", "sm")}Проверить снова</button></div>
      ${checks.length ? `<ul class="checks">${checks.map((c) => `<li class="${c.level}">${ico(icon[c.level])}<span><span class="sr">${word[c.level]}: </span>${html(c.text)}</span></li>`).join("")}</ul>` : '<p class="lead">Команда проверки ничего не вернула.</p>'}
      <p class="lead">Это вывод команды <b>duckbase doctor</b>. Результат обновляется не чаще раза в полминуты.</p></section>
    <section class="block"><div class="block-head"><h2>Ежедневные копии</h2><span class="spacer"></span><span class="meta">${plural(data.backups.length, ["копия", "копии", "копий"])}</span></div>
      ${rows ? `<div class="grid-wrap"><table class="grid static cards"><thead><tr>${["Дата", "Создана", "Размер", "Строк", "Файлов"].map((h, i) => `<th scope="col" class="${i > 1 ? "num" : ""}"><span class="th-btn">${h}</span></th>`).join("")}</tr></thead><tbody>${rows}</tbody></table></div>` : '<p class="lead">Копий пока нет. Первую делает команда <b>duckbase backup daily</b>.</p>'}</section>`;
  $("#recheck").addEventListener("click", openStatus);
}

// ---------- маршруты и оболочка ----------
function setDrawer(open) {
  side.classList.toggle("open", open);
  const btn = $("#side-toggle");
  btn.setAttribute("aria-expanded", open);
  btn.setAttribute("aria-label", open ? "Закрыть меню" : "Открыть меню");
  btn.innerHTML = ico(open ? "x" : "menu-2");
}
function route() {
  const [, section = "data", a, b] = decodeURIComponent(location.hash.replace(/^#/, "")).split("/");
  S.section = section;
  setDrawer(false);
  dropUndo();
  refreshFiles = null;
  $$("[data-nav]").forEach((el) => (el.dataset.nav === section ? el.setAttribute("aria-current", "page") : el.removeAttribute("aria-current")));
  if (section === "query") return openQuery();
  if (section === "files") return openFiles();
  if (section === "status") return openStatus();
  if (!S.tables.length) {
    view.innerHTML = `<header class="head"><h1 class="title">Данные</h1></header>${stateBlock("В базе пока нет таблиц", "Таблицы создают миграции: команда duckbase migrate.")}`;
    return;
  }
  const known = a && S.tables.includes(a);
  if (!known && S.noTable) {
    // все вкладки закрыты: таблица сама не открывается заново
    closeSheet();
    S.table = null;
    renderTables();
    view.innerHTML = `${tabStrip()}<div class="view">${stateBlock("Таблица не открыта", "Выберите таблицу в списке слева или откройте её кнопкой с плюсом.")}</div>`;
    wireTabStrip();
    return;
  }
  const name = known ? a : (S.table && S.tables.includes(S.table) ? S.table : null) || S.tables.find((t) => !t.startsWith("duckbase_")) || S.tables[0];
  if (a !== name) history.replaceState(null, "", `#/data/${enc(name)}`);
  openTable(name, b);
}
$("#table-filter").addEventListener("input", renderTables);
$("#table-new").addEventListener("click", openTableNew);
$("#side-toggle").addEventListener("click", () => {
  if (app.classList.contains("rail") && !matchMedia("(max-width: 1180px)").matches) {
    app.classList.remove("rail");
    const b = $("#side-collapse");
    if (b) b.innerHTML = ico("layout-sidebar-left-collapse");
    return;
  }
  setDrawer(!side.classList.contains("open"));
});
$("#menu-open").addEventListener("click", () => setDrawer(true));
$("#scrim").addEventListener("click", () => {
  if (side.classList.contains("open")) setDrawer(false);
  else closeSheet();
});
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (menuEl) return closeMenu();
  if (side.classList.contains("open")) setDrawer(false);
  else if (!sheet.hidden) {
    if (S.confirm) {
      S.confirm = false;
      renderSheet();
    } else closeSheet();
  }
});
window.addEventListener("hashchange", route);
view.innerHTML = `<header class="head"><h1 class="title">&nbsp;</h1></header><div class="grid-wrap" style="margin-top:24px">${skeleton()}</div>`;
loadSide()
  .then(route)
  .catch((e) => {
    view.innerHTML = `<header class="head"><h1 class="title">${html(e.title || "Нет связи")}</h1></header>${stateBlock(e.title ? "Студия остановилась, чтобы не показать чужие данные" : "Студия не достучалась до базы", why(e),`<button class="btn" type="button" id="reload-page">${ico("refresh", "sm")}Повторить</button>`, true)}`;
    $("#reload-page").addEventListener("click", () => location.reload());
  });
