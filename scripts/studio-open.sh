#!/usr/bin/env bash
# Открыть студию duckbase проекта на сервере одной командой (macOS):
#   scripts/studio-open.sh <ssh-адрес> <проект> [--readonly]
#   например: scripts/studio-open.sh root@203.0.113.10 shop
#             scripts/studio-open.sh root@203.0.113.10 shop --readonly   (только чтение)
# Что делает: находит свободный порт на этом компьютере (8091 и дальше), кладёт пароль студии в буфер
# (без перевода строки), запускает студию на сервере с туннелем, открывает браузер. Ctrl+C или закрытие окна —
# студия на сервере останавливается, туннель закрывается. Студии разных проектов работают одновременно.
set -uo pipefail

HOST=${1:?"Укажите ssh-адрес сервера, например root@203.0.113.10"}
PROJECT=${2:?"Укажите проект, например shop"}
MODE=${3:-}
case "$MODE" in
  "" | --readonly) ;;
  *) printf '%s\n' "Третий аргумент — только --readonly"; exit 2 ;;
esac
DUCKBASE=${DUCKBASE_BIN:-/opt/duckbase/venv/bin/duckbase}
NO_OPEN=${STUDIO_NO_OPEN:-0}   # 1 — не открывать браузер (для проверки)

say() { printf '%s\n' "$*"; }

port_busy() { lsof -nP -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1; }

# Студий на сервере может быть несколько (разные проекты, разные порты). Если студия этого проекта уже открыта —
# спросить, остановить ли её. [p]ython3 — шаблон не совпадает с текстом самой этой команды (иначе pgrep/pkill
# находят собственный shell); «( |$)» — чтобы проект shop не находил студию проекта shop2.
mine="[p]ython3 $DUCKBASE studio $PROJECT( |\$)"
running=$(ssh -o ConnectTimeout=10 "$HOST" "pgrep -f '$mine' >/dev/null && echo yes || echo no") || {
  say "Не удалось подключиться к $HOST"; exit 1; }
if [ "$running" = yes ]; then
  say "Студия проекта $PROJECT на сервере уже открыта (возможно, в другом окне или осталась от прошлого раза)."
  read -r -p "Остановить её и открыть заново? [д/н] " answer
  case "$answer" in
    # --stop заодно убирает pgweb, если он остался от прежней версии студии
    д|Д|y|Y|да|Да) ssh "$HOST" "pkill -f '$mine' ; $DUCKBASE studio --stop" >/dev/null 2>&1; sleep 1 ;;
    *) say "Оставляю как есть."; exit 0 ;;
  esac
fi

port=8091
while port_busy "$port"; do port=$((port + 1)); done

# Пароль — в буфер, без перевода строки в конце (с ним браузер не войдёт)
if ! ssh "$HOST" "tr -d '\n' < /etc/duckbase/studio.pass 2>/dev/null" | pbcopy; then
  say "Не удалось прочитать пароль студии на сервере"; exit 1
fi
[ -n "$(pbpaste)" ] || say "Пароля студии на сервере ещё нет — он появится при первом запуске; скопируйте потом: ssh $HOST cat /etc/duckbase/studio.pass"

cleanup() {
  trap - EXIT INT TERM HUP
  [ -n "${tunnel_pid:-}" ] && kill "$tunnel_pid" 2>/dev/null
  ssh "$HOST" "pkill -f '[p]ython3 $DUCKBASE studio $PROJECT --port $port( |\$)'" >/dev/null 2>&1
  say ""
  say "Студия закрыта."
}
trap cleanup EXIT INT TERM HUP

LOG=$(mktemp -t duckbase-studio-open)  # своё на каждое окно: две студии разом не перетирают журнал друг друга
say "Открываю студию проекта $PROJECT (порт $port)${MODE:+, только чтение}…"
# ExitOnForwardFailure: занятый порт — ошибка, а не молчаливый туннель на соседний адрес
ssh -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -tt -L "$port:127.0.0.1:$port" "$HOST" \
  "$DUCKBASE studio $PROJECT --port $port${MODE:+ $MODE}" > "$LOG" 2>&1 &
tunnel_pid=$!

for _ in $(seq 60); do
  code=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$port/" 2>/dev/null)
  [ "$code" = 401 ] || [ "$code" = 200 ] && break
  kill -0 "$tunnel_pid" 2>/dev/null || { say "Студия не запустилась:"; tail -5 "$LOG"; exit 1; }
  sleep 1
done
[ "$code" = 401 ] || [ "$code" = 200 ] || { say "Студия не ответила за минуту:"; tail -5 "$LOG"; exit 1; }

say ""
say "Готово: http://127.0.0.1:$port"
say "Логин: duckbase. Пароль уже в буфере — вставьте Cmd+V."
say "Закончили — нажмите Ctrl+C здесь или закройте окно."
[ "$NO_OPEN" = 1 ] || open "http://127.0.0.1:$port"

wait "$tunnel_pid"
