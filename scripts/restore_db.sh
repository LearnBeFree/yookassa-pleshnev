#!/usr/bin/env bash
# Восстановление SQLite из снимка в контейнере приложения.
#
# Использование: scripts/restore_db.sh <snapshot.sqlite3> [db_path] [--force]
#   snapshot — файл снимка на хосте (обязателен);
#   db_path  — путь к базе ВНУТРИ контейнера (по умолчанию $APP_DB_PATH
#              или /data/app.db);
#   --force  — перезаписать живую базу без интерактивного подтверждения.
#
# Безопасность: если целевая база уже существует, без --force скрипт
# спрашивает подтверждение (в неинтерактивном режиме — отказывается).
# Перед заменой делается страховочный снимок текущей базы и проверяется
# `PRAGMA quick_check`; при аварийном выходе сервис поднимается обратно (trap).
set -euo pipefail

usage() {
  echo "Использование: $0 <snapshot.sqlite3> [db_path] [--force]" >&2
}

SNAPSHOT=""
DB_PATH_ARG=""
FORCE=0
for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    -h|--help) usage; exit 0 ;;
    *)
      if [[ -z "$SNAPSHOT" ]]; then
        SNAPSHOT="$arg"
      elif [[ -z "$DB_PATH_ARG" ]]; then
        DB_PATH_ARG="$arg"
      else
        echo "Ошибка: лишний аргумент '$arg'" >&2
        usage
        exit 1
      fi
      ;;
  esac
done

if [[ -z "$SNAPSHOT" ]]; then
  usage
  exit 1
fi

if [[ ! -f "$SNAPSHOT" ]]; then
  echo "Ошибка: файл снимка не найден: $SNAPSHOT" >&2
  exit 1
fi

# Абсолютный путь резолвим ДО `cd`, иначе относительный аргумент потеряется.
SNAPSHOT_ABS="$(cd "$(dirname "$SNAPSHOT")" && pwd)/$(basename "$SNAPSHOT")"

DB_PATH="${DB_PATH_ARG:-${APP_DB_PATH:-/data/app.db}}"
SERVICE="${RESTORE_SERVICE:-app}"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [[ -z "$(docker compose ps -q "$SERVICE" 2>/dev/null)" ]]; then
  echo "Ошибка: стек не запущен (нет контейнера '$SERVICE'). Сначала: docker compose up -d" >&2
  exit 1
fi

# Проверяем целостность ВХОДНОГО снимка до необратимого шага: битый файл
# не должен останавливать сервис и трогать живую базу.
if ! docker compose run --rm --no-deps -T \
  --volume "${SNAPSHOT_ABS}:${SNAPSHOT_ABS}:ro" \
  --entrypoint python \
  "$SERVICE" -c '
import sqlite3, sys
path = sys.argv[1]
conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
result = conn.execute("PRAGMA quick_check").fetchone()[0]
conn.close()
print("quick_check входного снимка:", result)
sys.exit(0 if result == "ok" else 1)
' "$SNAPSHOT_ABS"; then
  echo "Ошибка: снимок '${SNAPSHOT_ABS}' не прошёл PRAGMA quick_check; сервис не остановлен." >&2
  exit 1
fi

# Защита живой базы: без --force перезаписываем только после подтверждения.
if docker compose exec -T "$SERVICE" test -f "$DB_PATH"; then
  if [[ "$FORCE" -ne 1 ]]; then
    if [[ -t 0 ]]; then
      read -r -p "База '$DB_PATH' существует и будет перезаписана. Продолжить? [y/N] " answer
      if [[ ! "$answer" =~ ^[Yy]$ ]]; then
        echo "Отменено." >&2
        exit 1
      fi
    else
      echo "Ошибка: база '$DB_PATH' уже существует. Повторите с --force." >&2
      exit 1
    fi
  fi

  # Страховочный снимок текущей базы до необратимого шага.
  SAFETY_OUTPUT="$(scripts/snapshot_db.sh "$DB_PATH")"
  echo "$SAFETY_OUTPUT"
fi

SERVICE_STOPPED=0
restore_service() {
  if [[ "$SERVICE_STOPPED" -eq 1 ]]; then
    docker compose start "$SERVICE" >/dev/null 2>&1 || true
    echo "Сервис '$SERVICE' возвращён после прерывания." >&2
  fi
}
trap restore_service EXIT

# Останавливаем сервис, чтобы приложение не писало в базу во время замены.
docker compose stop "$SERVICE"
SERVICE_STOPPED=1

# Восстановление в одноразовом контейнере: снимок смонтирован по тому же
# абсолютному пути, целевая база — в том же томе, что и у остановленного
# сервиса. Зависимости не поднимаем (--no-deps).
docker compose run --rm --no-deps -T \
  --volume "${SNAPSHOT_ABS}:${SNAPSHOT_ABS}:ro" \
  --entrypoint python \
  "$SERVICE" scripts/_db_helper.py restore \
  --src "$SNAPSHOT_ABS" --dst "$DB_PATH"

# Поднимаем сервис обратно.
docker compose start "$SERVICE"
SERVICE_STOPPED=0

# Ждём готовности /health внутри контейнера.
echo "Ожидание готовности сервиса '$SERVICE'..."
for _ in $(seq 1 30); do
  if docker compose exec -T "$SERVICE" python -c \
    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)" \
    >/dev/null 2>&1; then
    echo "Сервис '$SERVICE' готов (/health ok). База восстановлена из $SNAPSHOT_ABS"
    exit 0
  fi
  sleep 1
done

echo "Ошибка: сервис '$SERVICE' не ответил на /health за 30 с после восстановления." >&2
exit 1