# duckbase 0.1 — API

Клиент с интерфейсом supabase-py поверх asyncpg. Код, написанный для supabase-py, работает без правок, пока он
пользуется только тем, что перечислено ниже. Всё остальное падает громко — `NotImplementedError` с названием метода.

## Подключение

```python
from duckbase import APIError, create_client, from_env

db = await create_client(
    "postgresql://app:…@127.0.0.1:5433/app",
    storage_dir="/var/lib/duckbase/app/storage",   # папка файлов: внутри public/ и private/ (раздел «Файлы»)
    public_url="https://app.example.uz",
    signing_key="…",
    schema="public", min_size=1, max_size=4,
)
db = await from_env()          # DUCKBASE_DSN, DUCKBASE_STORAGE_DIR, DUCKBASE_PUBLIC_URL, DUCKBASE_SIGNING_KEY, DUCKBASE_POOL_MAX
await db.close()
```

`from_env(prefix)` читает те же переменные с другим префиксом. Пустое значение (`VAR=` в `.env`) считается
незаданным; без `<prefix>DSN` — `RuntimeError`.

Каждое соединение пула открывается с `timezone = UTC` и `application_name = duckbase`.

## Построитель запросов

```python
rows = (await db.table("users").select("*").eq("id", 42).limit(1).execute()).data
await db.table("admins").upsert(payload, on_conflict="telegram_id").execute()
await db.table("requests").select("*").or_("name.ilike.%иван%,phone.ilike.%1234567").execute()
res = await db.table("users").select("id", count="exact").limit(1).execute()   # res.count
```

**Поддерживается:**

| Что | Методы |
|---|---|
| Действия | `select(*columns, count=None)`, `insert(json)`, `update(json)`, `upsert(json, on_conflict="", ignore_duplicates=False)`, `delete()` |
| Фильтры | `eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `like`, `ilike`, `is_`, `in_`, `not_`, `or_`, `match`, `filter` |
| Модификаторы | `order(column, desc=False, nullsfirst=None)`, `limit(n)`, `range(start, end)`, `single()`, `maybe_single()` |
| Выполнение | `await execute()` → `APIResponse(data, count)` |

Подробности:

- `select("a, b")`, `select("a", "b")` — одно и то же, как в postgrest-py; `select()` — `*`. Вложенные таблицы (`courses(name)`), псевдонимы
  (`name:full_name`), приведения (`id::text`), JSON-пути (`data->x`) и `!inner` — `NotImplementedError`.
- `count` — только `"exact"`; `"planned"` и `"estimated"` — `NotImplementedError`.
- `like`/`ilike`: `*` в шаблоне — то же, что `%`, как в PostgREST.
- `is_(column, value)` принимает `None`, `True`, `False`, `"null"`, `"true"`, `"false"`.
- `eq`/`neq`/`in_` с `None` — `TypeError`: для NULL есть `is_()`.
- Значения фильтров: `bool`, `int`, `float`, `Decimal`, `str`, `datetime`, `date`, `UUID`. Прочее — `TypeError`.
- `not_` отрицает следующий фильтр (у `match` — только первое равенство, как в supabase-py).
  `not_.or_(...)` — `NotImplementedError` сразу при вызове `or_`: postgrest-py в этом случае `or` не отрицает,
  а переносит отрицание на следующий фильтр. Отрицание группы пишется внутри строки: `or_("not.and(a.eq.1,b.eq.2)")`.
- `or_(...)` и `filter(column, op, criteria)` разбирают синтаксис PostgREST: `and(...)`, `or(...)`, `not.`,
  значения в двойных кавычках, `in.(1,2)`. Операторы вне списка выше — `NotImplementedError`.
- `order` складывается по вызовам. `range(a, b)` — строки с `a` по `b` включительно.
- `single()`: ровно одна строка → `data` — словарь, иначе `APIError` с кодом `PGRST116`.
  `maybe_single()`: ноль строк → `data = None`, больше одной — `PGRST116`. Если `single()`/`maybe_single()`
  стоят на изменении и строк не одна, изменение откатывается (как в PostgREST).
- `insert`, `update`, `upsert`, `delete` возвращают затронутые строки.
- `upsert` без `on_conflict` работает по первичному ключу; обновляются колонки из данных, не входящие в цель
  конфликта. `ignore_duplicates=True` — существующая строка не меняется, в ответе её нет.
  Если в данных **только** колонки цели конфликта («убедиться, что строка-связка есть»), существующая строка всё равно
  возвращается (её ключ «обновляется» тем же значением, срабатывают триггеры обновления) — как PostgREST с
  merge-duplicates; пустой ответ в этом случае — только при `ignore_duplicates=True`.
- `insert({})` — строка из значений по умолчанию; `insert([])` и `update({})` — ответ `[]` без запроса.
- `order`, `limit`, `range` разрешены только у `select`, фильтры — у `select`, `update`, `delete`. Иначе —
  `NotImplementedError`.

## Правила поведения

- Всё, чего нет в списке, — `NotImplementedError` с названием метода (`rpc`, `contains`, `text_search`, …).
  Молча «примерно так же» не бывает. Псевдонимы supabase-py тоже не поддерживаются: `db.from_(...)` — пишите
  `db.table(...)`.
- Отказ сделан через `__getattr__`, поэтому `hasattr(db, "rpc")` и `getattr(builder, "x", default)` у клиента и
  построителя не возвращают `False` или значение по умолчанию, а бросают `NotImplementedError`.
- `update` и `delete` без фильтра — `APIError` с кодом `21000` ещё до обращения к базе.
- Имена таблиц и колонок сверяются с каталогом базы и берутся в кавычки, значения идут только параметрами:
  подставить SQL через строку поиска нельзя. Значение фильтра приводится к типу колонки без модификатора
  (`varchar`, `numeric`, `bpchar`, а не `varchar(3)`, `numeric(10,2)`): `eq("code", "abcdef")` не совпадёт с `'abc'`,
  а `eq("amt", "2.555")` — с `2.56`.
  Домены разворачиваются до базового типа (и у элементов массивов), поэтому CHECK домена к значению фильтра
  не применяется — это намеренно: фильтр только сравнивает. Вставка и обновление идут по объявленному типу, домен там
  проверяется.
  Фильтры по колонкам-массивам доменов (`short3[]`, `num2[]`) и по доменам над enum не поддерживаются: они падают
  с `APIError` 42883 (`operator does not exist`), неверного результата не бывает. Для таких колонок — `db.sql`.
- Неизвестная таблица — `PGRST205`, колонка — `42703`. Перед ошибкой каталог перечитывается один раз, поэтому таблицы
  и колонки, добавленные миграцией, видны без перезапуска.
- `APIError.code` — код Postgres (`23505`, `23503`, `22P02` …) или `PGRST*`; есть `message`, `details`, `hint`.
- Часовой пояс сессии — UTC, как в Supabase: даты в ответах выглядят так же (`2026-11-25T05:00:00+00:00`).
- Типы в ответе построителя — как в JSON от PostgREST: даты и `uuid` — строки, `numeric` — число, `json` —
  словари и списки, массивы — списки.

## Отличия от supabase-py

1. **Нет потолка в 1000 строк.** `select("*")` возвращает все строки. Старый код, который дочитывает таблицу
   страницами через `.range()`, продолжает работать.
2. **Пакетная вставка требует одинаковых ключей.** `insert([{"a": 1}, {"a": 2, "b": 3}])` — `APIError` с кодом
   `PGRST102`, ничего не вставлено. supabase-py в этом случае дополняет недостающие ключи сам.
3. **`maybe_single()` при нуле строк возвращает ответ с `data = None`**, а не `None` вместо ответа.
4. **Порядок текста — по правилам сортировки (collation) базы duckbase, а не Supabase.** От них зависят `order()` по
   текстовой колонке и `gt`/`gte`/`lt`/`lte` по тексту. В образе `postgres:17-alpine` (библиотека musl) языковых правил
   нет: порядок побайтовый, по кодам символов — все заглавные латинские раньше строчных (`"Zebra" < "apple"`), `Ё`/`ё`
   вне алфавита (`Ё` раньше `А`, `ё` после `я`), латиница, кириллица и знаки препинания идут блоками. Если база Supabase
   работает с `en_US.UTF-8`, упорядоченные чтения на duckbase вернут те же строки **в другом порядке**, а сравнения
   `gt`/`lt` по тексту — другие строки. `parity` этого не видит: он сравнивает строки по первичному ключу, а не по
   позиции. Как проверить — в Supabase и в duckbase (одни и те же запросы):

   ```sql
   select datcollate, datctype, datlocprovider from pg_database where datname = current_database();
   select 'Zebra' < 'apple' as zebra_first, 'ёж' < 'яма' as yo_in_alphabet;
   ```

   Совпали ответы — порядок одинаковый. У Supabase провайдер `i` (ICU) — создайте базу с той же локалью ICU:
   `duckbase init … --icu-locale en-US` (подробно — абзац «Порядок текста» в [SERVER.md](SERVER.md)). Не совпали
   при провайдере `c` — выбирать образ и локаль нужно **до** `duckbase init`: правила
   сортировки базы потом не меняются без пересоздания базы. `duckbase doctor` печатает строку «порядок текста» с
   локалью базы проекта.

## Сырой SQL: `db.sql`

Запасной выход для нового кода — joins, агрегаты, всё, чего нет в построителе.

```python
rows = await db.sql.fetch("select u.id, count(*) from users u join orders o on o.user_id = u.id where u.id = $1 group by 1", 42)
row = await db.sql.fetchrow("select * from users where id = $1", 42)      # dict или None
n = await db.sql.fetchval("select count(*) from users")
status = await db.sql.execute("delete from sessions where expires_at < now()")   # "DELETE 3"

async with db.sql.transaction() as tx:        # одно соединение; исключение откатывает
    await tx.execute("update accounts set balance = balance - $1 where id = $2", 100, 1)
    await tx.execute("update accounts set balance = balance + $1 where id = $2", 100, 2)
```

**`db.sql` возвращает типы Python** (`datetime`, `Decimal`, `UUID`, `list`), строки — словарями. Построитель
возвращает типы JSON. Ошибки `db.sql` — исключения asyncpg как есть, без перевода в `APIError`.

## Файлы

`db.storage` (нужен `storage_dir`; без него — `RuntimeError`). Методы бакета асинхронные, как в supabase-py:
`db.storage.from_("avatars")` → `upload`, `download`, `remove`, `list`, `move`, `get_public_url`,
`create_signed_url`.

```python
db.storage.create_bucket("avatars", public=True)       # синхронно; повтор безопасен
await db.storage.from_("avatars").upload("u/1.webp", data, {"content-type": "image/webp", "upsert": "true"})
url = await db.storage.from_("avatars").get_public_url("u/1.webp")
# <public_url>/storage/v1/object/public/avatars/u/1.webp
```

- **Раскладка:** `<storage_dir>/public/<бакет>/…` и `<storage_dir>/private/<бакет>/…`. Публичность — свойство
  папки, а не настройки. Бакет не создаётся сам: опечатка в имени даёт 404, а не новую публичную папку.
- **Перезапись** только с `{"upsert": "true"}` (или `"x-upsert"`), иначе 409. Запись атомарная: временный файл и
  `os.replace`, оборванная запись не оставляет половинок.
- **Пути:** пустой, с `/` в начале, с `..`, `.`, `\`, нулевым байтом или ссылкой наружу бакета — 400.
- **Ошибки** — `StorageError` с `.status`: 400 плохой путь или имя бакета, либо публичная ссылка закрытого бакета;
  404 нет бакета или файла; 409 файл уже есть без `upsert`; 500 бакет лежит в обеих папках или не задан `public_url`.
- **`list()`:** элемент — `{"name", "id", "metadata": {"size", "mimetype"}, "updated_at"}`; у папок `id` и `metadata`
  равны `None`. `id` файла — `<бакет>/<путь>`, не uuid. `list()` по пути файла возвращает `[]`. Поддерживаются
  только опции `limit` и `offset`, остальные (`search`, `sortBy`) — `NotImplementedError`. Символические ссылки
  в списке не показываются.
- **Тип файла:** `content-type` из `upload` не сохраняется; `mimetype` в `list()` угадывается по расширению.
- `remove` папки — 400 (ничего не удаляется); `move` не перезаписывает существующий файл (409).

### Временные ссылки на закрытые файлы

`Storage(root, public_url=…, signing_key=…)` — без `signing_key` и `public_url` `create_signed_url` даёт `RuntimeError`.

```python
res = await db.storage.from_("cheat-sheets").create_signed_url("a.pdf", 600, {"download": "Шпаргалка.pdf"})
res["signedURL"]  # <public_url>/storage/v1/object/sign/cheat-sheets/a.pdf?token=…&expires=<unix>&download=…
```

- Только для закрытого бакета и существующего обычного файла: публичный бакет — 400, нет файла (или папка, ссылка) — 404,
  `expires_in` не положительное целое — 400. `options["download"]`: строка — имя, `True` — последний сегмент пути.
  Другие опции — `NotImplementedError`.
- Подпись (HMAC-SHA256) покрывает бакет, путь, срок и имя; подмена любой части или просрочка — 403.

Роут выдачи (нужен extra `fastapi`; ядро FastAPI не импортирует):

```python
from duckbase.fastapi import storage_router

app.include_router(storage_router(lambda: db.storage))   # GET и HEAD /storage/v1/object/sign/{bucket}/{path}
```

- Любой отказ (нет или кривые параметры, публичный или неизвестный бакет, плохой путь, неверная или просроченная
  подпись) — `403` с одним и тем же телом. Подпись верна, но файла нет — `404`. Успех — `200`, пустое тело и
  `X-Accel-Redirect: <internal_prefix>/<бакет>/<путь>`, `Content-Type` по расширению, `Cache-Control: private, no-store`,
  при `download` — `Content-Disposition: attachment; filename*=UTF-8''…`. `HEAD` отвечает тем же кодом и заголовками
  без тела (проверки ссылок и мониторинг шлют `HEAD`).
- **nginx:** берите шаблон из серверного набора — `server/nginx/storage.conf.template` (`duckbase kit`, шаг 6 в
  [SERVER.md](SERVER.md)) вместе с `server/nginx/duckbase-http.conf`. Не пишите локации руками: в шаблоне `^~` (иначе
  regex-локации проекта перехватят файлы), `internal` у закрытой папки для `internal_prefix` (по умолчанию
  `/_duckbase_private`), `X-Content-Type-Options: nosniff` и `Content-Security-Policy: sandbox` для HTML/SVG/XML — без них
  загруженный HTML или SVG выполнил бы скрипты с правами приложения.

- `serve_directly=True` — приложение отдаёт байты само (`FileResponse`); только для локальной разработки без nginx.
