// Мост для tests/test_studio_sql.py: читает со входа список вызовов [имя функции, …аргументы] в JSON,
// вызывает функции core.mjs и печатает список ответов: { ok: значение } или { error: текст }.
import * as core from "../../src/duckbase/_studio/core.mjs";

let input = "";
for await (const chunk of process.stdin) input += chunk;
const answers = JSON.parse(input).map(([name, ...args]) => {
  try {
    return { ok: core[name](...args) };
  } catch (e) {
    return { error: e.message };
  }
});
process.stdout.write(JSON.stringify(answers));
