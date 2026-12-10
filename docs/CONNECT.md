# Подключение к новому проекту

duckbase состоит из двух слоёв, и проект берёт нужный:

- **серверный набор** (база, файлы, бэкапы, миграции, студия — просмотр и правка таблиц и файлов) — нужен всем;
- **клиент в стиле supabase-py** — только проектам, написанным на supabase-py.

Выберите путь: **(а)** проект на supabase-py — [ниже](#путь-а-проект-на-supabase-py); **(б)** проект на SQLAlchemy
(или любой другой, который ходит в базу сам) — [ниже](#путь-б-проект-на-sqlalchemy). Сервер с Postgres, папками и
файлом настроек сначала готовится по [SERVER.md](SERVER.md): без него нет строки подключения. Если данные уже лежат
в Supabase, переезд — отдельный документ: [FROM-SUPABASE.md](FROM-SUPABASE.md).

## Установка пакета

В `requirements.txt` проекта — строка с тегом версии (пакет ставится только по тегу, не по ветке):

```text
duckbase[fastapi,backup] @ git+https://github.com/debugTheDuck/duckbase-kit.git@v0.3.1
```

Репозиторий открытый, ключ доступа не нужен. Extras выбираются под проект: `fastapi` — для роута закрытых
файлов, `backup` — на машине, где запускаются бэкапы, `supabase` — только там, где выполняется перенос из Supabase;
ядро без extras зависит лишь от `asyncpg`.

```bash
pip install -r requirements.txt
```

Команда ставит пакет и все остальные зависимости проекта; программа `duckbase` появляется в том же окружении.

## Общее для обоих путей: проект на сервере

Подробные шаги и объяснения — в [SERVER.md](SERVER.md); здесь только то, что нужно проекту.

```bash
duckbase init <project> --user <unix-user> --public-url https://<site>
```

Команда (от root, после того как поднят Postgres) создаёт роль и базу `<project>`, папки файлов и копий и файл настроек
`/etc/duckbase/<project>.env` со строкой подключения, путями и ключом подписи; печатается только путь к файлу.
`<unix-user>` — пользователь, от которого работает приложение; ему нужна своя основная группа (причина — в SERVER.md).

```bash
duckbase bucket create <project> avatars --public
```

Команда создаёт открытый бакет: папку в `public/`, её отдаёт nginx по ссылке `<site>/storage/v1/object/public/avatars/…`.

```bash
duckbase bucket create <project> cheats --private
```

Команда создаёт закрытый бакет: папку в `private/`, доступную только по подписанной временной ссылке.

Приложение читает настройки из переменных окружения (`DUCKBASE_DSN`, `DUCKBASE_STORAGE_DIR`, `DUCKBASE_PUBLIC_URL`,
`DUCKBASE_SIGNING_KEY`, `DUCKBASE_POOL_MAX`; таблица ключей — в [SERVER.md](SERVER.md)). Один из способов — в юните
systemd приложения указать файл проекта:

```ini
[Service]
EnvironmentFile=/etc/duckbase/<project>.env
```

> **Не проверено на машине разработки** (там нет systemd). Не подключайте файл проекта в оболочке командой `. файл`:
> значение `DUCKBASE_PG_EXEC=docker exec -i duckbase-postgres` оболочка исполнит как команду. Тот же файл содержит
> секреты (строку подключения, ключ подписи, токен Telegram, если вы его вписали): приложение получит их все.

## Путь (а): проект на supabase-py

Клиент duckbase повторяет интерфейс supabase-py: запросы `db.table(...)…execute()` и файлы `db.storage.from_(...)`
остаются как есть, меняется только создание клиента и импорт ошибки.

**1. Создание клиента.** Было (supabase-py):

```python
from supabase import create_async_client

db = await create_async_client(SUPABASE_URL, SUPABASE_KEY)
```

Стало (duckbase):

```python
from duckbase import create_client, from_env

db = await from_env()   # DUCKBASE_DSN, DUCKBASE_STORAGE_DIR, DUCKBASE_PUBLIC_URL, DUCKBASE_SIGNING_KEY, DUCKBASE_POOL_MAX
# то же явно:
db = await create_client(dsn, storage_dir="/var/lib/duckbase/app/storage", public_url="https://app.example.uz",
                         signing_key=signing_key)
await db.close()        # при остановке приложения
```

`from_env("APP_")` читает те же переменные с другим префиксом; пустое значение (`VAR=` в `.env`) считается
незаданным, без `DUCKBASE_DSN` — `RuntimeError`.

**2. Ошибки.** `APIError` импортируется из `duckbase`; поле `.code` — код Postgres (`23505` и т. д.), как у supabase-py:

```python
from duckbase import APIError, StorageError

try:
    await db.table("users").insert({"id": 1}).execute()
except APIError as e:
    if e.code == "23505":
        ...
```

Ошибки файлов — `StorageError` с полем `.status` (404, 409 …). Если проект переезжает постепенно и клиент выбирается
переключателем, ловите оба класса: `from postgrest.exceptions import APIError as SupabaseAPIError`, затем
`except (SupabaseAPIError, APIError)`.

**3. Что не поддерживается.** Полный список — в [API.md](API.md) (разделы «Построитель запросов», «Правила поведения»,
«Отличия от supabase-py», «Файлы»); здесь — то, обо что код старого проекта споткнётся чаще всего. Всё, чего нет в API.md,
даёт `NotImplementedError` с названием метода или оператора, а не «примерно такой же» результат.

- **Фильтры и операторы вне списка** (`contains`, `text_search`, …) и неизвестные операторы в строках `or_()` и
  `filter()` — `NotImplementedError`. Поддерживаются `eq, neq, gt, gte, lt, lte, like, ilike, is_, in_, not_, or_,
  match, filter`; `not_.or_(...)` не поддерживается (отрицание пишется внутри строки: `or_("not.and(a.eq.1,b.eq.2)")`).
- **Вложенные выборки в `select`** (`courses(name)`), псевдонимы (`name:full_name`), приведения (`id::text`), JSON-пути и
  `!inner` — `NotImplementedError`; `count` — только `"exact"`. Для join'ов и агрегатов — `db.sql` (обычный SQL, типы Python).
- **Массивы доменов и домены над enum** в фильтрах падают с `APIError` 42883: неверного результата не бывает, но такие
  колонки фильтруются через `db.sql`.
- **Хранилище:** `list()` понимает только `limit` и `offset` (`search`, `sortBy` — `NotImplementedError`); `content-type` при
  загрузке не сохраняется (тип угадывается по расширению); у `create_signed_url` только опция `download`.
- **Нет вообще:** авторизации, realtime, `rpc`, функций, псевдонима `db.from_()` (пишите `db.table()`). Любое обращение
  к такому атрибуту клиента — `NotImplementedError`, поэтому `hasattr(db, "rpc")` не вернёт `False`, а бросит исключение.
- **Отличия в поведении:** нет потолка в 1000 строк; `update` и `delete` без фильтра — `APIError` 21000; пакетная вставка
  с разными наборами ключей — `PGRST102`; `maybe_single()` при нуле строк возвращает ответ с `data = None`.

Тесты на собственной подделке клиента (например, свой `FakeSupabase`) менять не нужно: они не обращаются к настоящему клиенту.

**4. Миграции схемы.** Схему дальше ведут SQL-файлы (подробности — [MIGRATIONS.md](MIGRATIONS.md)):

```bash
export DUCKBASE_DSN="$(sed -n 's/^DUCKBASE_DSN=//p' /etc/duckbase/<project>.env)"
```

Команда читает строку подключения из файла проекта и кладёт её в переменную окружения: значение не набирается руками и
не попадает в историю оболочки (файл пишет `init` в виде `KEY=value` без кавычек).

```bash
duckbase migrate --dir db/migrations
```

Команда применяет по порядку ещё не применённые файлы `NNNN_имя.sql`, каждый в своей транзакции; строка подключения
берётся из переменной окружения `DUCKBASE_DSN` (в аргументах её нет).

## Путь (б): проект на SQLAlchemy

Клиент не нужен: проект берёт только серверный набор.

**Шаг 1. Сервер.** `duckbase init`, бакеты — как в разделе «Общее для обоих путей». Пакет ставится с extras `backup` (на
машине, где идут бэкапы) и, если нужен роут закрытых файлов, `fastapi`.

**Шаг 2. Строка подключения** — `DUCKBASE_DSN` из `/etc/duckbase/<project>.env` (роль приложения, `127.0.0.1:5433`, поэтому
приложение должно работать на том же сервере). Строка начинается с `postgresql://`; для SQLAlchemy замените схему на имя
вашего драйвера, остальное — без изменений: `postgresql+asyncpg://…` или `postgresql+psycopg://…`.

**Шаг 3. Файлы** — через `duckbase.storage.Storage` напрямую:

```python
import os
from pathlib import Path

from duckbase import Storage

storage = Storage(
    Path(os.environ["DUCKBASE_STORAGE_DIR"]),
    public_url=os.environ.get("DUCKBASE_PUBLIC_URL"),
    signing_key=os.environ.get("DUCKBASE_SIGNING_KEY"),
)
avatars = storage.from_("avatars")
await avatars.upload("u/1.webp", data, {"content-type": "image/webp", "upsert": "true"})
url = await avatars.get_public_url("u/1.webp")   # <public_url>/storage/v1/object/public/avatars/u/1.webp
```

Методы бакета асинхронные; `create_bucket` — синхронный. Подробности и ошибки — раздел «Файлы» в [API.md](API.md).

**Шаг 4. Бэкапы и миграции** — те же команды, что и для всех (`duckbase backup …`, `duckbase migrate …`); бэкап не зависит
от того, чем проект ходит в базу. Если схему уже ведёт Alembic, не запускайте оба инструмента на одних и тех же таблицах:
выберите один.

## Закрытые файлы: роут и nginx

Закрытый бакет отдаётся не напрямую: приложение проверяет подпись и срок ссылки, а файл отдаёт nginx по заголовку
`X-Accel-Redirect`. Нужны extra `fastapi`, `signing_key` (его создаёт `init`) и `public_url` (он есть в файле проекта,
если при `init` указали `--public-url`).

```python
from contextlib import asynccontextmanager

from fastapi import FastAPI

from duckbase import from_env
from duckbase.fastapi import storage_router

state = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    state["db"] = await from_env()
    yield
    await state["db"].close()


app = FastAPI(lifespan=lifespan)
app.include_router(storage_router(lambda: state["db"].storage))   # GET /storage/v1/object/sign/{bucket}/{path}
```

Для проекта без клиента вместо `state["db"].storage` передайте объект `Storage` из раздела (б). Ссылку выдаёт
`await storage.from_("cheats").create_signed_url("a.pdf", 600, {"download": "Шпаргалка.pdf"})` — ответ `signedURL` вида
`<public_url>/storage/v1/object/sign/cheats/a.pdf?token=…&expires=…`. Любой отказ в доступе (чужая подпись, срок,
публичный или неизвестный бакет) — одинаковый `403`; подпись верна, но файла нет — `404`.

Кусок конфига nginx лежит в серверном наборе. Набор уже скопирован шагом 1 [SERVER.md](SERVER.md) (`duckbase kit`):
файлы — в `/opt/duckbase/server/nginx/`. `storage.conf.template` содержит три локации (открытые файлы, подписанные ссылки,
закрытая папка `/_duckbase_private/` с `internal`), `duckbase-http.conf` — карту для контекста `http {}`. Как их
подставить в `server {}` проекта и проверить `nginx -t` — шаг 6 в [SERVER.md](SERVER.md). Если проект не за nginx,
`storage_router(..., serve_directly=True)` отдаёт файл сам — только для локальной разработки.

> **Не проверено на машине разработки:** nginx и `X-Accel-Redirect` (раскодирование имени файла с пробелами и `%`)
> проверены только тестами на текст. Проверьте на сервере: открытый файл по ссылке, закрытый по подписанной, закрытый
> по прямой ссылке (`/_duckbase_private/…` снаружи должно давать 404).

## Проверка после подключения

```bash
duckbase doctor <project> --user <unix-user>
```

Команда прогоняет проверки: файл проекта и его права, база и её часовой пояс, папки файлов и бакеты, ключ `age`, возраст
последней ежедневной копии, свободное место, инструменты Postgres; код 1, если хоть одна проверка провалена
(что считается ошибкой — в [SERVER.md](SERVER.md)).

```bash
duckbase backup daily <project>
```

Команда делает одну ежедневную копию вручную (дамп базы и снимок файлов) в папку копий проекта.

```bash
duckbase backup verify <project>
```

Команда восстанавливает свежую ежедневную копию во временную базу и сверяет число строк с манифестом; при сбое — тревога
и код 1.

Затем восстановите **настоящую** недельную копию по [BACKUP.md](BACKUP.md): копия, которую ни разу не восстановили, не копия.
