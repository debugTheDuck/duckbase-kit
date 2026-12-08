# duckbase

> **English.** duckbase is a small self-hosted alternative to Supabase for Python projects that live on their own
> server: Postgres 17 in Docker next to the app, a supabase-py–compatible client on asyncpg, files on disk with signed
> URLs, SQL migrations, encrypted (age) backups shipped to Telegram with restore verification, an on-demand web studio
> over an SSH tunnel, and a Supabase → duckbase migration with parity checks and rollback. Docs are in Russian.
> Install: `pip install "duckbase[fastapi,backup] @ git+https://github.com/debugTheDuck/duckbase-kit.git@v0.3.0"`.
> A [Claude Code skill](#скилл-для-claude-code) is included. MIT license.

Лёгкая самостоятельная замена Supabase для небольших проектов на своём сервере: база Postgres, файлы на диске,
SQL-миграции, шифрованные бэкапы в Telegram и перенос из Supabase. Для кода на supabase-py есть клиент с тем же
интерфейсом поверх asyncpg: запросы почти не меняются, а база стоит на том же сервере, что и приложение. Проектам на
SQLAlchemy клиент не нужен: они берут серверный набор и ходят в ту же базу сами.

## Что входит

- **Клиент в стиле supabase-py** (`create_client`, `from_env`): `table().select/insert/update/upsert/delete`, фильтры,
  `order/limit/range/single`, ошибка `APIError` с кодом Postgres; рядом — прямой SQL и транзакции (`db.sql`).
  Всё, чего в списке нет, падает громко: `NotImplementedError`. [docs/API.md](docs/API.md)
- **Файлы на диске**: бакеты `public/` и `private/`, ссылки той же формы, что у Supabase, временные подписанные ссылки,
  готовый роут для FastAPI и кусок конфига nginx.
- **Миграции**: пронумерованные `.sql`, каждая в своей транзакции, контрольные суммы. [docs/MIGRATIONS.md](docs/MIGRATIONS.md)
- **Бэкапы**: копия базы и файлов каждые 3 часа, раз в неделю — проверка восстановлением, шифрование ключом `age`
  и отправка частями в Telegram. [docs/BACKUP.md](docs/BACKUP.md)
- **Серверный набор**: Postgres 17 в Docker на `127.0.0.1:5433`, таймеры systemd, команды
  `duckbase init`, `bucket`, `doctor`. [docs/SERVER.md](docs/SERVER.md)
- **Студия**: веб-интерфейс по требованию (`duckbase studio`, только `127.0.0.1`, пароль) — таблицы с правкой,
  запросы SQL, файлы бакетов с загрузкой, копии и проверки. [docs/SERVER.md](docs/SERVER.md)
- **Перенос из Supabase и обратно**: копия схемы, данных и файлов, сверка, замена ссылок, откат.
  [docs/FROM-SUPABASE.md](docs/FROM-SUPABASE.md)

## Что не входит

Это сознательные не-цели:

- авторизация пользователей;
- realtime;
- PostgREST / HTTP-API к базе;
- edge-функции;
- трансформация картинок;
- постоянно работающая веб-панель: студия (`duckbase studio`) включается по требованию и только через SSH-туннель.

Диалект запросов узкий: нет вложенных выборок (`select("*, courses(name)")`), `rpc`, полнотекстового поиска и
операторов вне списка в API.md. Для таких запросов — `db.sql` с обычным SQL.

## Установка

Пакет ставится из этого репозитория по тегу версии:

```text
duckbase[fastapi,backup] @ git+https://github.com/debugTheDuck/duckbase-kit.git@v0.3.0
```

Ядро зависит только от `asyncpg`; остальное — extras: `fastapi` (роут закрытых файлов), `backup` (шифрование и
Telegram), `supabase` (перенос из Supabase). Подробно — в [docs/CONNECT.md](docs/CONNECT.md).

## Пример

Этот пример запускает тест `test_readme_usage_example_runs_as_written`; нужна переменная окружения `DUCKBASE_DSN`
(пустая база, в которой можно создать таблицу).

```python
import asyncio

from duckbase import APIError, from_env


async def main():
    db = await from_env()
    await db.sql.execute("create table if not exists users (id serial primary key, name text unique)")
    await db.table("users").insert({"name": "Ann"}).execute()
    rows = (await db.table("users").select("*").eq("name", "Ann").execute()).data
    print(rows)  # [{'id': 1, 'name': 'Ann'}]
    try:
        await db.table("users").insert({"name": "Ann"}).execute()
    except APIError as e:
        print(e.code)  # 23505
    await db.close()


asyncio.run(main())
```

## Сервер

Серверный набор копируется командой и ставится по [docs/SERVER.md](docs/SERVER.md):

```bash
duckbase kit /opt/duckbase/server
```

Команда копирует в папку `compose.yml`, шаблон nginx и таймеры systemd (если хоть один файл уже есть, ничего не копирует).

```bash
duckbase init <project> --user <unix-user> --public-url https://<site>
```

Команда от root создаёт роль и базу Postgres, папки файлов и копий и файл настроек `/etc/duckbase/<project>.env`.

## Документы

| Документ | О чём |
|---|---|
| [docs/CONNECT.md](docs/CONNECT.md) | подключить к новому проекту: на supabase-py или на SQLAlchemy |
| [docs/FROM-SUPABASE.md](docs/FROM-SUPABASE.md) | переезд с Supabase, сверка, откат |
| [docs/API.md](docs/API.md) | клиент, хранилище, что поддерживается и чем отличается от supabase-py |
| [docs/MIGRATIONS.md](docs/MIGRATIONS.md) | миграции схемы |
| [docs/BACKUP.md](docs/BACKUP.md) | бэкапы, шифрование, восстановление |
| [docs/SERVER.md](docs/SERVER.md) | установка на сервер, ключи файла проекта, студия |

## Тесты

Нужны Python 3.12 и [uv](https://docs.astral.sh/uv/), а также бинарники PostgreSQL 17 (`initdb`, `pg_ctl`, `pg_dump`,
`pg_restore`, `psql`, `createdb`, `dropdb`) в `PATH`: тесты сами поднимают временный кластер.

```bash
uv run pytest -q
```

Команда ставит зависимости и запускает все тесты. Если `initdb` и `pg_ctl` не найдены, прогон останавливается сразу с
пояснением (это не пропуск); вместо временного кластера можно задать `DUCKBASE_TEST_DSN` — DSN суперпользователя уже
работающего кластера. Консольная программа `age` (и `age-keygen`) нужна трём тестам совместимости в
`tests/test_backup_weekly.py`; без неё они пропускаются, остальное проходит.

```bash
uv run ruff check .
```

Проверка стиля (ещё `uv run ruff format --check .`); в CI те же проверки и `pytest -q` (`.github/workflows/ci.yml`).

Интерфейс студии: запросы SQL строятся в браузере, поэтому у них свои тесты — на Node (нужен Node 22 или новее):

```bash
node --test tests/js/core.test.mjs
```

Те же запросы `pytest` выполняет на временном Postgres (`tests/test_studio_sql.py`); без Node эти тесты на своей машине
пропускаются, а в CI — падают. Часть из них идёт через слой данных самой студии — тем же путём, что запрос из страницы.

## Известные ограничения

- Студия собирает текст запроса в браузере (значения — литералами с экранированием, а не параметрами); экранирование
  в `core.mjs` покрыто тестами на настоящем Postgres.
- Пароль студии общий для всех проектов сервера (`/etc/duckbase/studio.pass`). Студия ходит в базу ролью приложения:
  пароль студии равен доступу к данным.
- Режим только чтения (`duckbase studio <проект> --readonly`) — защита от случайной правки, а не граница доступа:
  запись запрещает сам Postgres, команды с побочным действием, которые `READ ONLY` пропускает (`LOCK`, `NOTIFY`,
  `pg_terminate_backend` и подобные), студия отклоняет по тексту запроса. Отдельной роли только с `SELECT` пока нет.
- Удаление таблиц и файлов, создание бакетов и смена типа колонки из студии не сделаны.
- Часовой пояс таймеров и копий — `Asia/Tashkent`, см. [docs/SERVER.md](docs/SERVER.md).

## Скилл для Claude Code

В папке [`skills/duckbase`](skills/duckbase/SKILL.md) лежит скилл: он подсказывает Claude, когда брать duckbase и где
в документах нужные шаги. Поставить как плагин:

```text
/plugin marketplace add debugTheDuck/duckbase-kit
/plugin install duckbase@duckbase-kit
```

Или скопировать папку `skills/duckbase` в `~/.claude/skills/`.

## Лицензия

[MIT](LICENSE). Иконки студии — [Tabler Icons](https://github.com/tabler/tabler-icons) (MIT), шрифты — Inter, Inter
Tight и Martian Mono (SIL OFL 1.1); тексты лицензий лежат рядом с ними в `src/duckbase/_studio/`.
