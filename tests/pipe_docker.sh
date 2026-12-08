#!/usr/bin/env bash
# Подмена `docker` в тестах (tests/test_pipes.py кладёт её в PATH под именем docker).
#
# Принимает ровно ту команду, которую duckbase.pgtools.build_argv собирает для
# DUCKBASE_PG_EXEC="docker exec -i <контейнер>":
#     docker exec -e ИМЯ … -i <контейнер> <инструмент> <аргументы…>
# и запускает инструмент так, как его видит контейнер на сервере:
#   - stdin и stdout инструмента — трубы (cat с обеих сторон), а не файлы: pg_dump не может
#     записать смещения блоков, pg_restore не может перематывать вход;
#   - окружение — только переменные, названные через -e (и PATH, HOME, TMPDIR для запуска).
# Каждый вызов дописывает имя инструмента в файл из DUCKBASE_PIPE_LOG (если задан).
set -euo pipefail

if [ "${1:-}" != "exec" ]; then
  echo "pipe_docker: ожидалась команда exec, получено: ${1:-<пусто>}" >&2
  exit 125
fi
shift

keep=" PATH HOME TMPDIR "
while [ $# -gt 0 ]; do
  case "$1" in
    -e)
      [ $# -ge 2 ] || { echo "pipe_docker: -e без имени" >&2; exit 125; }
      case "$2" in
        *=*) echo "pipe_docker: значение в аргументах -e (секрет попал бы в список процессов)" >&2; exit 125 ;;
      esac
      keep="$keep$2 "
      shift 2
      ;;
    -i) shift ;;
    -*) echo "pipe_docker: неизвестный флаг $1" >&2; exit 125 ;;
    *) break ;;
  esac
done
if [ $# -lt 2 ]; then
  echo "pipe_docker: нет имени контейнера или инструмента" >&2
  exit 125
fi
shift # имя контейнера

if [ -n "${DUCKBASE_PIPE_LOG:-}" ]; then
  echo "$1" >>"$DUCKBASE_PIPE_LOG"
fi

for name in $(compgen -e); do
  case "$keep" in
    *" $name "*) ;;
    *) unset "$name" 2>/dev/null || true ;;
  esac
done

cat | "$@" | cat
