// Тесты чистых функций студии: node --test tests/js/
import assert from "node:assert/strict";
import { test } from "node:test";

import * as core from "../../src/duckbase/_studio/core.mjs";

const col = (name, type, extra = {}) => ({ name, type, nullable: true, ...extra });
const COLS = [col("id", "bigint"), col("name", "text"), col("paid", "numeric"), col("active", "boolean"), col("meta", "jsonb")];

test("ql: значение с переносом строки записывается в одну строку", () => {
  const lit = core.ql("первая\n--вторая\r\n   третья");
  assert.ok(!/[\n\r]/.test(lit), lit);
  assert.equal(lit, "E'первая\\n--вторая\\r\\n   третья'");
});

test("ql: кавычка и обратная черта", () => {
  assert.equal(core.ql("it's"), "'it''s'");
  assert.equal(core.ql("a\\b'c"), "E'a\\\\b''c'");
});

test("ql: нулевой байт отклоняется", () => {
  assert.throws(() => core.ql("a\u0000b"), /нулевой байт/);
});

test("qi: кавычки удваиваются, управляющие знаки и пустое имя отклоняются", () => {
  assert.equal(core.qi('a"b'), '"a""b"');
  assert.throws(() => core.qi("a\nb"));
  assert.throws(() => core.qi(""));
});

test("построенные запросы пишут каждое значение в одну строку", () => {
  const row = [7, "было\n-- строка\n  с отступом", "1.5", true, '{"a":1}'];
  const list = [{ col: COLS[1], was: row[1], now: "стало\n--x\n   y" }];
  for (const sql of [
    core.updateSQL({ table: "t", cols: COLS, pk: ["id"], row, list }),
    core.deleteSQL({ table: "t", cols: COLS, pk: ["id"], rows: [row] }),
    core.insertSQL({ table: "t", entries: [{ col: COLS[1], value: "a\n--b" }] }),
  ]) {
    // перенос внутри значения — \n в E'…': запрос в «Рентгене» и в истории читается строка за строкой
    for (const line of sql.split("\n")) assert.ok(!line.trim().startsWith("--"), line);
  }
});

test("updateSQL: ключ, прежние значения в условии, json сравнивается как jsonb", () => {
  const cols = [col("id", "integer"), col("j", "json"), col("n", "text")];
  const sql = core.updateSQL({
    table: "t",
    cols,
    pk: ["id"],
    row: [5, '{"a":1}', null],
    list: [
      { col: cols[1], was: '{"a":1}', now: '{"a":2}' },
      { col: cols[2], was: null, now: "x" },
    ],
  });
  assert.match(sql, /^UPDATE "t"\nSET "j" = '\{"a":2\}',\n {4}"n" = 'x'\nWHERE "id" = '5'/);
  assert.match(sql, /"j"::jsonb IS NOT DISTINCT FROM '\{"a":1\}'::jsonb/);
  assert.match(sql, /"n" IS NOT DISTINCT FROM NULL/);
  assert.match(sql, /\nRETURNING \*;$/);
});

test("ключ без значения или неточное большое число — отказ, а не запрос по «null»", () => {
  const cols = [col("id", "bigint"), col("n", "text")];
  const list = [{ col: cols[1], was: "a", now: "b" }];
  assert.throws(() => core.updateSQL({ table: "t", cols, pk: ["missing"], row: [1, "a"], list }), /ключ/i);
  assert.throws(() => core.deleteSQL({ table: "t", cols, pk: ["id"], rows: [[undefined, "a"]] }), /ключ/i);
  assert.throws(() => core.deleteSQL({ table: "t", cols, pk: ["id"], rows: [[null, "a"]] }), /ключ/i);
  assert.throws(() => core.deleteSQL({ table: "t", cols, pk: ["id"], rows: [[2 ** 53 + 2, "a"]] }), /точно/);
  assert.match(core.deleteSQL({ table: "t", cols, pk: ["id"], rows: [["9007199254740993", "a"]] }), /'9007199254740993'/);
});

test("deleteSQL: одна строка, несколько строк, составной ключ", () => {
  const cols = [col("a", "integer"), col("b", "text")];
  assert.equal(core.deleteSQL({ table: "t", cols, pk: ["a"], rows: [[1, "x"]] }), `DELETE FROM "t"\nWHERE "a" = '1'\nRETURNING *;`);
  assert.equal(
    core.deleteSQL({ table: "t", cols, pk: ["a"], rows: [[1, "x"], [2, "y"]] }),
    `DELETE FROM "t"\nWHERE "a" IN ('1', '2')\nRETURNING *;`,
  );
  assert.equal(
    core.deleteSQL({ table: "t", cols, pk: ["a", "b"], rows: [[1, "x"], [2, "y"]] }),
    `DELETE FROM "t"\nWHERE ("a", "b") IN (('1', 'x'), ('2', 'y'))\nRETURNING *;`,
  );
  assert.throws(() => core.deleteSQL({ table: "t", cols, pk: [], rows: [[1, "x"]] }), /ключ/i);
  assert.throws(() => core.deleteSQL({ table: "t", cols, pk: ["a"], rows: [] }));
});

test("affected: число строк из «Rows Affected» и из строк RETURNING", () => {
  assert.equal(core.affected({ columns: ["Rows Affected"], rows: [[0]] }), 0);
  assert.equal(core.affected({ columns: ["Rows Affected"], rows: [[3]] }), 3);
  assert.equal(core.affected({ columns: ["id", "n"], rows: [[1, "a"]] }), 1);
  assert.equal(core.affected({ columns: ["id"], rows: [] }), 0);
  assert.equal(core.affected({}), 0);
});

test("literal: числа, логика, json", () => {
  assert.equal(core.literal(COLS[2], "1 500,50"), "1500.50");
  assert.equal(core.literal(COLS[0], "-12"), "-12");
  assert.throws(() => core.literal(COLS[0], "1.5"), /целое/);
  assert.throws(() => core.literal(COLS[2], "1e5; drop table t"), /число/);
  assert.equal(core.literal(COLS[3], "true"), "true");
  assert.equal(core.literal(COLS[3], "anything"), "false");
  assert.equal(core.literal(COLS[1], null), "NULL");
  assert.throws(() => core.literal(COLS[4], "{не json"), /JSON/);
  assert.equal(core.literal(COLS[4], '{"a":"b\\nc"}'), `E'{"a":"b\\\\nc"}'`);
});

test("insertSQL: пустые поля пропускаются, обязательное без значения — отказ", () => {
  const req = col("title", "text", { nullable: false });
  const auto = col("id", "bigint", { nullable: false, auto: true });
  assert.equal(
    core.insertSQL({ table: "t", entries: [{ col: auto, value: "" }, { col: req, value: "a" }] }),
    `INSERT INTO "t" ("title")\nVALUES ('a')\nRETURNING *;`,
  );
  assert.equal(core.insertSQL({ table: "t", entries: [{ col: auto, value: "" }] }), `INSERT INTO "t" DEFAULT VALUES\nRETURNING *;`);
  assert.throws(() => core.insertSQL({ table: "t", entries: [{ col: req, value: "" }] }), /обязательное/);
});

test("defaultSQL учитывает тип колонки", () => {
  assert.equal(core.defaultSQL("007", "text"), "'007'");
  assert.equal(core.defaultSQL("007", "integer"), "007");
  assert.equal(core.defaultSQL("true", "text"), "'true'");
  assert.equal(core.defaultSQL("TRUE", "boolean"), "true");
  assert.equal(core.defaultSQL("now()", "timestamp with time zone"), "now()");
  assert.equal(core.defaultSQL("current_timestamp", "timestamp with time zone"), "current_timestamp");
  assert.equal(core.defaultSQL("'a''b'::text", "text"), "'a''b'::text");
  assert.equal(core.defaultSQL("привет", "text"), "'привет'");
  // попытка дописать второй запрос уходит в кавычки целиком
  assert.equal(core.defaultSQL("'a'; drop table t; select 'b'", "text"), "'''a''; drop table t; select ''b'''");
  assert.equal(core.defaultSQL("f(); drop table t", "text"), "'f(); drop table t'");
  assert.throws(() => core.defaultSQL("a\nb", "text"), /одну строку/);
});

test("alterColumnSQL: без BEGIN и COMMIT, имя проверяется только при смене", () => {
  const c = col("createdAt", "text", { nullable: true, def: null });
  assert.equal(core.alterColumnSQL({ table: "t", col: c, name: "createdAt", nullable: true, def: "" }), null);
  const sql = core.alterColumnSQL({ table: "t", col: c, name: "created_at", nullable: false, def: "x" });
  assert.equal(
    sql,
    `ALTER TABLE "t"\n  ALTER COLUMN "createdAt" SET NOT NULL,\n  ALTER COLUMN "createdAt" SET DEFAULT 'x';\nALTER TABLE "t" RENAME COLUMN "createdAt" TO "created_at";`,
  );
  assert.ok(!/BEGIN|COMMIT/.test(sql));
  assert.match(core.alterColumnSQL({ table: "t", col: c, name: "createdAt", nullable: false, def: "" }), /SET NOT NULL;$/);
  assert.throws(() => core.alterColumnSQL({ table: "t", col: c, name: "Bad Name", nullable: true, def: "" }), /Имя/);
});

test("addColumnSQL и createTableSQL: тип только из списка, имена проверяются", () => {
  assert.equal(
    core.addColumnSQL({ table: "t", name: "n", type: "integer", nullable: false, def: "0" }),
    `ALTER TABLE "t"\n  ADD COLUMN "n" integer NOT NULL DEFAULT 0;`,
  );
  assert.throws(() => core.addColumnSQL({ table: "t", name: "n", type: "int; drop table t", nullable: true, def: "" }), /Тип/);
  assert.equal(
    core.createTableSQL({ name: "visits", withId: true, withCreated: true, columns: [{ name: "who", type: "text", required: true }] }),
    `CREATE TABLE "visits" (\n  id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,\n  "who" text NOT NULL,\n  created_at timestamptz NOT NULL DEFAULT now()\n);`,
  );
  assert.throws(() => core.createTableSQL({ name: "v", withId: true, withCreated: false, columns: [{ name: "id", type: "text" }] }), /дважды/);
  assert.throws(() => core.createTableSQL({ name: "v", withId: false, withCreated: false, columns: [] }), /хотя бы одна/);
  assert.throws(() => core.createTableSQL({ name: "V", withId: true, withCreated: false, columns: [] }), /Имя/);
});

test("isReadOnly: без вопроса идёт только одиночный запрос чтения", () => {
  for (const sql of [
    "select * from t",
    "  -- комментарий\n select 1;",
    "/* a */ SELECT ';' as x",
    "show server_version",
    "table t",
    "values (1)",
    "explain select 1",
    "with a as (select 1) select * from a",
    'select "update" from t',
    "select 'delete from t'",
  ])
    assert.equal(core.isReadOnly(sql), true, sql);
  for (const sql of [
    "select 1; delete from t",
    "with d as (delete from t returning *) select * from d",
    "explain analyze delete from t",
    "explain (analyze) select 1",
    "do $$ begin delete from t; end $$",
    "call p()",
    "merge into t using s on true when matched then delete",
    "copy t from stdin",
    "select * into t2 from t",
    "update t set a = 1",
    "insert into t values (1)",
    "begin",
    "",
    "-- только комментарий",
    "select 1 /* незакрытый",
    "select $$x$$; drop table t",
  ])
    assert.equal(core.isReadOnly(sql), false, sql);
});

test("numberText: знак не теряется", () => {
  assert.equal(core.numberText("-0.5"), "-0,5");
  assert.equal(core.numberText("12.50"), "12,50");
  assert.match(core.numberText("-1234567"), /^-1\s234\s567$/);
  assert.match(core.numberText("9007199254740993"), /^9\s007\s199\s254\s740\s993$/);
  assert.equal(core.numberText("abc"), null);
});

test("timeText: время без пояса не сдвигается, время суток показывается как есть", () => {
  const tz = process.env.TZ;
  process.env.TZ = "Asia/Tashkent"; // пояс браузера не совпадает с UTC: время без пояса всё равно не сдвигается
  try {
    assert.match(core.timeText("2026-11-26T10:30:00", "timestamp without time zone"), /26\.11\.2026.*10:30/);
    assert.match(core.timeText("2026-11-26T10:30:00.123456", "timestamp without time zone"), /26\.11\.2026.*10:30/);
    assert.match(core.timeText("2026-11-26", "date"), /^26\.11\.2026$/);
    assert.equal(core.timeText("10:30:00", "time without time zone"), "10:30:00");
    assert.equal(core.timeText("10:30:00+05:00", "time with time zone"), "10:30:00+05:00");
    assert.notEqual(core.timeText("2026-11-26T05:30:00+00:00", "timestamp with time zone"), null);
  } finally {
    if (tz === undefined) delete process.env.TZ;
    else process.env.TZ = tz;
  }
  // прежний вид ответа (pgweb: буква Z у времени без пояса) тоже понимается
  assert.match(core.timeText("2026-11-26T10:30:00Z", "timestamp without time zone"), /26\.11\.2026.*10:30/);
  assert.match(core.timeText("2026-11-26T00:00:00Z", "date"), /^26\.11\.2026$/);
  assert.equal(core.timeText("0000-01-01T10:30:00Z", "time without time zone"), "10:30:00");
  assert.equal(core.timeText("не дата", "date"), null);
  assert.equal(core.dateText("2026-11-26"), "26.11.2026");
  assert.equal(core.dateText(".2026-11-26.partial"), null);
});

test("toCSV: кавычки, запятые, переносы, пусто", () => {
  assert.equal(core.toCSV(["a", "b"], [[1, 'x,"y"'], [null, "l1\nl2"]]), '﻿a,b\r\n1,"x,""y"""\r\n,"l1\nl2"\r\n');
});

test("toObjects: строки запроса в список объектов", () => {
  assert.deepEqual(core.toObjects(["a", "b"], [[1, null]]), [{ a: 1, b: null }]);
});

test("plural и bytes", () => {
  assert.match(core.plural(1, ["строка", "строки", "строк"]), /^1 строка$/);
  assert.match(core.plural(12, ["строка", "строки", "строк"]), /^12 строк$/);
  assert.match(core.plural(22, ["строка", "строки", "строк"]), /^22 строки$/);
  assert.equal(core.bytes(512), "512 байт");
  assert.equal(core.bytes(1536), "1,5 КБ");
});

test("sameColumns: порядок и имена", () => {
  assert.equal(core.sameColumns(["a", "b"], [{ name: "a" }, { name: "b" }]), true);
  assert.equal(core.sameColumns(["a", "b", "c"], [{ name: "a" }, { name: "b" }]), false);
  assert.equal(core.sameColumns(["b", "a"], [{ name: "a" }, { name: "b" }]), false);
});

test("rowKey и findByKey: строка находится по ключу после перезагрузки", () => {
  const cols = [col("id", "integer"), col("n", "text")];
  const key = core.rowKey(cols, ["id"], [2, "b"]);
  assert.equal(core.findByKey(cols, ["id"], [[1, "a"], [2, "b"]], key), 1);
  assert.equal(core.findByKey(cols, ["id"], [[1, "a"]], key), -1);
  assert.equal(core.rowKey(cols, [], [2, "b"]), null);
});
