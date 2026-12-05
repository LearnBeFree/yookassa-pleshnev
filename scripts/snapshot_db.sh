#!/usr/bin/env bash
# WAL-безопасный снимок SQLite из контейнера приложения с ротацией.
#
# Использование: scripts/snapshot_db.sh [db_path] [dest_dir]
#   db_path  — путь к базе ВНУТРИ контейнера (по умолчанию $APP_DB_PATH
#              или /data/app.db из docker-compose);
#   dest_dir — каталог для снимков на хосте (по умолчанию backups/).
#
# Снимок делается через SQLite backup API (`scripts/_db_helper.py`), а не
# `cp` живого файла: `cp` может поймать базу посреди транзакции и WAL-записи.
set -euo pipefail

DB_PATH="${1:-${APP_DB_PATH:-/data/app.db}}"
DEST_DIR="${2:-${SNAPSHOT_DIR:-backups}}"
SERVICE="${SNAPSHOT_SERVICE:-app}"
REMOTE_SNAPSHOT="/tmp/snapshot.sqlite3"
KEEP="${SNAPSHOT_KEEP:-48}"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [[ -z "$(docker compose ps -q "$SERVICE" 2>/dev/null)" ]]; then
  echo "Ошибка: контейнер сервиса '$SERVICE' не запущен. Сначала: docker compose up -d" >&2
  exit 1
fi

mkdir -p "$DEST_DIR"
TIMESTAMP="$(date -u +%Y%m%d-%H%M%S)"
DEST_FILE="${DEST_DIR}/db-snapshot-${TIMESTAMP}.sqlite3"

# Временный файл внутри контейнера убирается на любом выходе.
cleanup() {
  docker compose exec -T "$SERVICE" rm -f "$REMOTE_SNAPSHOT" >/dev/null 2>&1 || true
}
trap cleanup EXIT

# На «свежем» стенде базы может ещё не быть: создаём пустой файл, чтобы
# снимок не падал. Если приложение уже стартовало, файл существует.
docker compose exec -T "$SERVICE" python -c \
  'import os, sqlite3, sys; path = sys.argv[1]; os.path.exists(path) or sqlite3.connect(path).close()' \
  "$DB_PATH"

# Консистентный снимок внутри контейнера через Python backup API (WAL-безопасно).
docker compose exec -T "$SERVICE" \
  python scripts/_db_helper.py backup --src "$DB_PATH" --dst "$REMOTE_SNAPSHOT"

# Забрать файл на хост.
docker compose cp "${SERVICE}:${REMOTE_SNAPSHOT}" "$DEST_FILE"

echo "Снимок готов: $DEST_FILE"

# Ротация: оставляем последние $KEEP снимков.
mapfile -t SNAPSHOTS < <(ls -1t "${DEST_DIR}"/db-snapshot-*.sqlite3 2>/dev/null || true)

if (( ${#SNAPSHOTS[@]} > KEEP )); then
  for stale in "${SNAPSHOTS[@]:KEEP}"; do
    rm -f "$stale"
  done
fi