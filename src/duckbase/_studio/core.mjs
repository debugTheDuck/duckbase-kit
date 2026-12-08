// Чистые функции студии: построение запросов SQL и оформление значений. Здесь нет работы со страницей,
// поэтому их проверяют тесты (node --test tests/js/) и выполнение на настоящем Postgres (tests/test_studio_sql.py).

// ---------- имена и значения в SQL ----------
const CONTROL = /[\u0000-\u001f\u007f]/;

export function qi(name) {
  const s = String(name);
  if (!s || CONTROL.test(s)) throw new Error("В имени таблицы или колонки есть недопустимый знак: работайте с ней запросом.");
  return '"' + s.replace(/"/g, '""') + '"';
}

// Значение всегда записывается в одну строку: перенос идёт как \n внутри E'…'. Так запрос в «Рентгене» и в истории
// читается строка за строкой, а строка значения, начатая с «--», не выглядит комментарием. (До базы текст доходит
// как есть; раньше, через pgweb, это было ещё и защитой: он обрезал строки и выбрасывал строки с «--».)
export function ql(value) {
  const s = String(value);
  if (s.includes("\u0000")) throw new Error("В значении есть нулевой байт: Postgres такой текст не хранит.");
  if (!/[\\\n\r]/.test(s)) return "'" + s.replace(/'/g, "''") + "'";
  return "E'" + s.replace(/\\/g, "\\\\").replace(/'/g, "''").replace(/\n/g, "\\n").replace(/\r/g, "\\r") + "'";
}

export const likeEsc = (s) => s.replace(/[\\%_]/g, (c) => "\\" + c);

export function kindOf(type = "") {
  if (/^(smallint|integer|bigint)/.test(type)) return "int";
  if (/^(numeric|decimal|real|double precision|money)/.test(type)) return "num";
  if (type === "boolean") return "bool";
  if (/^(timestamp|date|time)/.test(type)) return "time";
  if (/^json/.test(type)) return "json";
  return "text";
}

export function raw(value) {
  if (value === null || value === undefined) return null;
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

export function literal(col, value) {
  if (value === null) return "NULL";
  const k = kindOf(col.type);
  if (k === "bool") return value === "true" ? "true" : "false";
  if (k === "int" || k === "num") {
    const v = String(value).trim().replace(",", ".").replace(/\s/g, "");
    if (!/^-?\d+(\.\d+)?$/.test(v)) throw new Error(`В поле «${col.name}» нужно число.`);
    if (k === "int" && v.includes(".")) throw new Error(`В поле «${col.name}» нужно целое число.`);
    return v;
  }
  if (k === "json") {
    try {
      JSON.parse(value);
    } catch {
      throw new Error(`В поле «${col.name}» текст не разбирается как JSON.`);
    }
  }
  return ql(value);
}

// ---------- чтение ----------
export function whereSQL(cols, search) {
  const q = (search || "").trim();
  if (!q) return "";
  const pattern = ql("%" + likeEsc(q) + "%");
  return cols.map((c) => `${qi(c.name)}::text ILIKE ${pattern}`).join(" OR ");
}

const dirSQL = (dir) => (dir === "DESC" ? "DESC" : "ASC");

export function selectSQL({ table, cols, search, sort, dir }) {
  const where = whereSQL(cols, search);
  const lines = ["SELECT *", `FROM ${qi(table)}`];
  if (where) lines.push(`WHERE ${where}`);
  if (sort) lines.push(`ORDER BY ${qi(sort)} ${dirSQL(dir)}`);
  return lines.join("\n");
}

export function viewSQL({ table, cols, search, sort, dir, per, page }) {
  const limit = Math.max(1, Math.floor(Number(per)) || 50);
  const offset = (Math.max(1, Math.floor(Number(page)) || 1) - 1) * limit;
  return `${selectSQL({ table, cols, search, sort, dir })}\nLIMIT ${limit} OFFSET ${offset};`;
}

// Колонки первичного ключа по порядку, из каталога. Колонки из INCLUDE в ключ не входят (indnkeyatts).
// Служебные запросы пишутся в одну строку: см. ql.
export const pkSQL = (table) =>
  "select a.attname from pg_index i cross join lateral unnest(i.indkey::int2[]) with ordinality as k(attnum, ord) " +
  "join pg_attribute a on a.attrelid = i.indrelid and a.attnum = k.attnum " +
  `where i.indisprimary and k.ord <= i.indnkeyatts and i.indrelid = ${ql("public." + qi(table))}::regclass order by k.ord`;
// Автонумерация и вычисляемые колонки: вызов колонок таблицы их не отличает, а форме строки это нужно знать.
export const flagsSQL = (table) =>
  `select column_name, is_identity, is_generated from information_schema.columns where table_schema = 'public' and table_name = ${ql(table)}`;

// ---------- запись строк ----------
function keyValue(cols, name, row) {
  const i = cols.findIndex((c) => c.name === name);
  const v = i < 0 ? undefined : row[i];
  if (v === null || v === undefined)
    throw new Error(`У записи нет значения ключа «${name}»: изменить или удалить её можно только запросом.`);
  if (typeof v === "number" && Number.isInteger(v) && !Number.isSafeInteger(v))
    throw new Error(`Ключ «${name}» слишком велик, браузер не хранит его точно: работайте с записью запросом.`);
  return ql(raw(v));
}
function needKey(pk) {
  if (!pk || !pk.length) throw new Error("У таблицы нет первичного ключа: строки меняются только запросом.");
}

export function rowKey(cols, pk, row) {
  if (!pk || !pk.length || !row) return null;
  return pk.map((k) => raw(row[cols.findIndex((c) => c.name === k)])).join("\u0000");
}
export function findByKey(cols, pk, rows, key) {
  if (key === null || key === undefined) return -1;
  return rows.findIndex((r) => rowKey(cols, pk, r) === key);
}

// Прежние значения изменяемых полей стоят в условии: если строку успели изменить, запись не пройдёт.
// У типа json нет сравнения на равенство, поэтому он сравнивается как jsonb.
export function updateSQL({ table, cols, pk, row, list }) {
  needKey(pk);
  if (!list.length) throw new Error("Правок нет — записывать нечего.");
  const set = list.map((x) => `${qi(x.col.name)} = ${literal(x.col, x.now)}`).join(",\n    ");
  const key = pk.map((k) => `${qi(k)} = ${keyValue(cols, k, row)}`);
  const guard = list.map((x) => {
    const cast = x.col.type === "json" ? "::jsonb" : "";
    return `${qi(x.col.name)}${cast} IS NOT DISTINCT FROM ${x.was === null ? "NULL" : ql(x.was) + cast}`;
  });
  return `UPDATE ${qi(table)}\nSET ${set}\nWHERE ${[...key, ...guard].join("\n  AND ")}\nRETURNING *;`;
}

export function deleteSQL({ table, cols, pk, rows }) {
  needKey(pk);
  if (!rows.length) throw new Error("Строки не выбраны — удалять нечего.");
  let where;
  if (rows.length === 1) where = pk.map((k) => `${qi(k)} = ${keyValue(cols, k, rows[0])}`).join("\n  AND ");
  else if (pk.length === 1) where = `${qi(pk[0])} IN (${rows.map((r) => keyValue(cols, pk[0], r)).join(", ")})`;
  else where = `(${pk.map(qi).join(", ")}) IN (${rows.map((r) => `(${pk.map((k) => keyValue(cols, k, r)).join(", ")})`).join(", ")})`;
  return `DELETE FROM ${qi(table)}\nWHERE ${where}\nRETURNING *;`;
}

export function insertSQL({ table, entries }) {
  const names = [];
  const values = [];
  for (const { col, value } of entries) {
    if (col.gen) continue;
    if (value === "" || value === null || value === undefined) {
      if (!col.def && !col.auto && !col.nullable) throw new Error(`Поле «${col.name}» обязательное.`);
      continue;
    }
    names.push(qi(col.name));
    values.push(literal(col, value));
  }
  if (!names.length) return `INSERT INTO ${qi(table)} DEFAULT VALUES\nRETURNING *;`;
  return `INSERT INTO ${qi(table)} (${names.join(", ")})\nVALUES (${values.join(", ")})\nRETURNING *;`;
}

// Сколько строк затронул запрос. Студия отвечает двумя способами: строками из RETURNING или одной строкой
// «Rows Affected» с числом (запрос без строк в ответе). Понимаем оба ответа.
export function affected(res) {
  const rows = res?.rows || [];
  if (res?.columns?.length === 1 && res.columns[0] === "Rows Affected" && rows.length === 1) return Number(rows[0][0]) || 0;
  return rows.length;
}

// ---------- устройство таблиц ----------
export const NAME_RE = /^[a-z_][a-z0-9_]{0,62}$/;
export const NAME_HINT = "Имя: латинские строчные буквы, цифры и знак _, не с цифры.";
export const TYPES = [
  ["text", "Текст"],
  ["integer", "Целое число"],
  ["bigint", "Большое целое"],
  ["numeric", "Число с дробью"],
  ["boolean", "Да или нет"],
  ["date", "Дата"],
  ["timestamptz", "Дата и время"],
  ["jsonb", "JSON"],
  ["uuid", "UUID"],
];
function needType(type) {
  if (!TYPES.some(([t]) => t === type)) throw new Error("Тип колонки выбирается из списка.");
}
function needName(name) {
  if (!NAME_RE.test(name)) throw new Error(NAME_HINT);
}

// Значение по умолчанию. Строка в кавычках и вызов функции идут как есть; число, true/false и current_timestamp —
// только там, где они подходят типу колонки; всё остальное берётся в кавычки целиком («007» в текстовой колонке
// остаётся текстом, а не числом 7).
export function defaultSQL(value, type = "") {
  const v = String(value).trim();
  if (/[\n\r]/.test(v)) throw new Error("Значение по умолчанию пишется в одну строку.");
  if (/^'(?:[^']|'')*'(::[a-z_ ]+(\[\])?)?$/i.test(v) || /^[a-z_][a-z0-9_.]*\([^;]*\)$/i.test(v) || /^null$/i.test(v)) return v;
  const k = kindOf(type === "timestamptz" ? "timestamp with time zone" : type);
  if ((k === "int" || k === "num") && /^-?\d+(\.\d+)?$/.test(v)) return v;
  if (k === "bool" && /^(true|false)$/i.test(v)) return v.toLowerCase();
  if (k === "time" && /^(current_date|current_time|current_timestamp|localtime|localtimestamp)$/i.test(v)) return v;
  return ql(v);
}

// Несколько запросов в одном тексте Postgres и так выполняет одной транзакцией. BEGIN и COMMIT здесь не пишутся:
// файл с ними не принимают миграции duckbase, а в режиме только чтения студия такой текст и не выполнит.
export function alterColumnSQL({ table, col, name, nullable, def }) {
  if (name !== col.name) needName(name);
  const actions = [];
  if (nullable !== col.nullable) actions.push(`ALTER COLUMN ${qi(col.name)} ${nullable ? "DROP" : "SET"} NOT NULL`);
  if (def !== (col.def ?? ""))
    actions.push(def ? `ALTER COLUMN ${qi(col.name)} SET DEFAULT ${defaultSQL(def, col.type)}` : `ALTER COLUMN ${qi(col.name)} DROP DEFAULT`);
  const parts = [];
  if (actions.length) parts.push(`ALTER TABLE ${qi(table)}\n  ${actions.join(",\n  ")};`);
  if (name !== col.name) parts.push(`ALTER TABLE ${qi(table)} RENAME COLUMN ${qi(col.name)} TO ${qi(name)};`);
  return parts.length ? parts.join("\n") : null;
}

export function addColumnSQL({ table, name, type, nullable, def }) {
  needName(name);
  needType(type);
  return `ALTER TABLE ${qi(table)}\n  ADD COLUMN ${qi(name)} ${type}${nullable ? "" : " NOT NULL"}${def ? " DEFAULT " + defaultSQL(def, type) : ""};`;
}

export const dropColumnSQL = ({ table, name }) => `ALTER TABLE ${qi(table)} DROP COLUMN ${qi(name)};`;

export function renameTableSQL({ old, name }) {
  needName(name);
  return `ALTER TABLE ${qi(old)} RENAME TO ${qi(name)};`;
}

export function createTableSQL({ name, withId, withCreated, columns }) {
  needName(name);
  const lines = [];
  const seen = new Set();
  if (withId) {
    lines.push("id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY");
    seen.add("id");
  }
  if (withCreated) seen.add("created_at");
  for (const c of columns) {
    const col = (c.name || "").trim();
    if (!col) continue;
    if (!NAME_RE.test(col)) throw new Error(`Колонка «${col}»: ${NAME_HINT.toLowerCase()}`);
    if (seen.has(col)) throw new Error(`Колонка «${col}» названа дважды.`);
    needType(c.type);
    seen.add(col);
    lines.push(`${qi(col)} ${c.type}${c.required ? " NOT NULL" : ""}`);
  }
  if (withCreated) lines.push("created_at timestamptz NOT NULL DEFAULT now()");
  if (!lines.length) throw new Error("В таблице должна быть хотя бы одна колонка.");
  return `CREATE TABLE ${qi(name)} (\n  ${lines.join(",\n  ")}\n);`;
}

// ---------- разбор текста запроса из раздела «Запрос» ----------
// Разбор ровно настолько, чтобы отличить код от строк, имён в кавычках и комментариев. Возвращает код, в котором
// комментарии убраны, а содержимое кавычек и $$…$$ вырезано.
export function scan(sql) {
  let code = "";
  let open = false;
  const n = sql.length;
  let i = 0;
  while (i < n) {
    const c = sql[i];
    const d = sql[i + 1];
    if (c === "-" && d === "-") {
      const end = sql.indexOf("\n", i);
      i = end < 0 ? n : end;
      code += " ";
    } else if (c === "/" && d === "*") {
      let depth = 1;
      i += 2;
      while (i < n && depth) {
        if (sql.startsWith("/*", i)) (depth++, (i += 2));
        else if (sql.startsWith("*/", i)) (depth--, (i += 2));
        else i++;
      }
      if (depth) open = true;
      code += " ";
    } else if (c === "'" || c === '"') {
      const esc = c === "'" && /(^|[^a-z0-9_$])e$/i.test(code);
      let j = i + 1;
      let closed = false;
      while (j < n) {
        if (esc && sql[j] === "\\") j += 2;
        else if (sql[j] === c) {
          if (sql[j + 1] === c) j += 2;
          else {
            closed = true;
            break;
          }
        } else j++;
      }
      if (!closed) open = true;
      code += c + c;
      i = j + 1;
    } else if (c === "$" && !/[a-z0-9_$]$/i.test(code)) {
      const tag = /^\$(?:[A-Za-z_\u0080-￿][\w\u0080-￿]*)?\$/.exec(sql.slice(i, i + 80));
      if (!tag) {
        code += c;
        i++;
        continue;
      }
      const end = sql.indexOf(tag[0], i + tag[0].length);
      if (end < 0) open = true;
      code += "$$";
      i = end < 0 ? n : end + tag[0].length;
    } else {
      code += c;
      i++;
    }
  }
  return { code, open };
}

export const statements = (sql) =>
  scan(sql)
    .code.split(";")
    .map((s) => s.trim())
    .filter(Boolean);

// Без подтверждения выполняется только одиночный запрос чтения. Всё, что студия не распознала как чтение,
// считается изменяющим: несколько запросов разом, WITH с изменением внутри, EXPLAIN ANALYZE, DO, CALL, COPY…
// Функцию с побочным действием внутри SELECT (setval, nextval) так не распознать.
export function isReadOnly(sql) {
  const { code, open } = scan(sql);
  if (open) return false;
  const list = code
    .split(";")
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean);
  if (list.length !== 1) return false;
  const s = list[0];
  if (/^(show|table|values)\b/.test(s)) return true;
  if (/^explain\b/.test(s)) return !/\banaly[sz]e\b/.test(s);
  if (/^(select|with)\b/.test(s)) return !/\b(insert|update|delete|merge|into)\b/.test(s);
  return false;
}

// ---------- оформление значений ----------
const nf = new Intl.NumberFormat("ru-RU");
const dtfLocal = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "short" });
const dtfUTC = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "short", timeZone: "UTC" });
const dfUTC = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeZone: "UTC" });

export const number = (n) => nf.format(n);

export function plural(n, forms) {
  const a = Math.abs(n) % 100;
  const b = a % 10;
  const f = a > 10 && a < 20 ? forms[2] : b === 1 ? forms[0] : b >= 2 && b <= 4 ? forms[1] : forms[2];
  return `${nf.format(n)} ${f}`;
}

export function bytes(n) {
  if (n < 1024) return `${n} байт`;
  const units = ["КБ", "МБ", "ГБ", "ТБ"];
  let v = n / 1024;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v >= 100 ? Math.round(v) : v.toFixed(1).replace(".", ",")} ${units[i]}`;
}

export const pgSize = (s) => String(s).replace("bytes", "байт").replace("kB", "КБ").replace("MB", "МБ").replace("GB", "ГБ");

export const shortType = (t) =>
  t
    .replace("timestamp with time zone", "timestamptz")
    .replace("timestamp without time zone", "timestamp")
    .replace("character varying", "varchar")
    .replace("double precision", "float8");

// Число с разрядами по-русски. Знак берётся отдельно: у «-0.5» целая часть — ноль, и минус иначе пропадал.
export function numberText(value) {
  const m = /^(-?)(\d+)(?:\.(\d+))?$/.exec(String(value));
  if (!m) return null;
  return (m[1] ? "-" : "") + nf.format(BigInt(m[2])) + (m[3] ? "," + m[3] : "");
}

// Время без пояса и дату показываем как записано в базе, без сдвига на пояс браузера; время суток — текстом;
// время с поясом — в поясе браузера. Студия отдаёт время без пояса без буквы Z (ISO), прежний ответ pgweb — с Z.
export function timeText(value, type = "") {
  let text = String(value);
  if (/^time/.test(type) && !/^timestamp/.test(type)) {
    const m = /T(.+?)Z?$/.exec(text);
    return m ? m[1] : text;
  }
  const zoned = /with time zone|timestamptz/.test(type);
  // без пояса в тексте Date прочитал бы время как местное: читаем его как UTC и так же показываем
  if (!zoned && /T\d\d:\d\d(:\d\d(\.\d+)?)?$/.test(text)) text += "Z";
  const d = new Date(text);
  if (Number.isNaN(d.getTime())) return null;
  if (type === "date") return dfUTC.format(d);
  return (zoned ? dtfLocal : dtfUTC).format(d).replace(",", "");
}
export const localTime = (ms) => dtfLocal.format(new Date(ms)).replace(",", "");

// Дата из имени папки копии (ГГГГ-ММ-ДД). Чужое имя — null, а не исключение.
export function dateText(name) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(String(name))) return null;
  const d = new Date(name + "T00:00:00Z");
  return Number.isNaN(d.getTime()) ? null : dfUTC.format(d);
}

export const guessKind = (v) =>
  typeof v === "number" ? "int" : typeof v === "boolean" ? "bool" : typeof v === "string" && /^-?\d+\.\d+$/.test(v) ? "num" : "text";

export const sameColumns = (names, cols) => names.length === cols.length && names.every((n, i) => n === cols[i].name);

// ---------- выгрузка ----------
function csvField(v) {
  if (v === null || v === undefined) return "";
  const s = typeof v === "object" ? JSON.stringify(v) : String(v);
  return /[",\n\r]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
}
// Метка в начале файла нужна Excel, чтобы он прочитал кириллицу.
export const toCSV = (columns, rows) => "﻿" + [columns, ...rows].map((r) => r.map(csvField).join(",") + "\r\n").join("");
export const toObjects = (columns, rows) => rows.map((r) => Object.fromEntries(columns.map((c, i) => [c, r[i] ?? null])));
