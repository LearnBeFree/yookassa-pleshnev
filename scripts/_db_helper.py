"""Консистентный бэкап и восстановление SQLite через Python backup API.

Общий помощник для `scripts/snapshot_db.sh` и `scripts/restore_db.sh`:
работает внутри контейнера приложения и не зависит от CLI `sqlite3`.
`sqlite3.Connection.backup()` копирует базу на уровне страниц с учётом
активного WAL — это тот же механизм, что у `.backup`, поэтому снимок
согласован даже при незавершённых записях (в отличие от `cp` живого файла).

Команды:
    python scripts/_db_helper.py backup  --src /data/app.db --dst /tmp/snapshot.sqlite3
    python scripts/_db_helper.py restore --src /snapshot.sqlite3 --dst /data/app.db
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

WAL_SUFFIXES = ("-wal", "-shm")


def _remove_wal_sidecars(db_path: Path) -> None:
    """Удалить рядом с базой осиротевшие файлы `-wal`/`-shm`."""
    for suffix in WAL_SUFFIXES:
        sidecar = Path(str(db_path) + suffix)
        if sidecar.exists():
            try:
                sidecar.unlink()
            except OSError as exc:
                print(f"не удалось удалить {sidecar}: {exc}", file=sys.stderr)
                raise


def _backup(src: Path, dst: Path) -> None:
    """Скопировать `src` в `dst` через backup API (WAL-безопасно).

    Источник открывается строго read-only (URI `mode=ro`): при восстановлении
    снимок бывает смонтирован как отдельный файл в каталог, куда у процесса нет
    прав записи. Открытие read-write заставляло SQLite создавать рядом `-wal`
    и падать с «attempt to write a readonly database».
    """
    if not src.is_file():
        raise FileNotFoundError(f"исходная база не найдена: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    dst_conn = sqlite3.connect(dst)
    try:
        src_conn.backup(dst_conn)
        # Снимок должен быть самодостаточным: переводим копию в режим
        # rollback-journal (DELETE), чтобы у неё не было спутников -wal/-shm.
        # Иначе при восстановлении read-only открытие WAL-снимка требует
        # записать -shm рядом с файлом, а каталог снимка может быть недоступен
        # на запись — SQLite падает с «attempt to write a readonly database».
        dst_conn.execute("PRAGMA journal_mode=DELETE")
    finally:
        dst_conn.close()
        src_conn.close()


def _restore(src: Path, dst: Path) -> None:
    """Восстановить `dst` из снимка `src`, убрав устаревшие `-wal`/`-shm`.

    Осиротевшие файлы журнала рядом с целевой базой удаляются до и после
    восстановления: иначе SQLite может применить к новой странице старый WAL.
    """
    if not src.is_file():
        raise FileNotFoundError(f"снимок не найден: {src}")
    _remove_wal_sidecars(dst)
    _backup(src, dst)
    _remove_wal_sidecars(dst)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Бэкап/восстановление SQLite")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in ("backup", "restore"):
        sub = subparsers.add_parser(name)
        sub.add_argument("--src", required=True, type=Path, help="источник")
        sub.add_argument("--dst", required=True, type=Path, help="назначение")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI: выполняет `backup` или `restore`, ненулевой код при ошибке."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "backup":
            _backup(args.src, args.dst)
        else:
            _restore(args.src, args.dst)
    except (OSError, sqlite3.Error) as exc:
        print(f"ошибка {args.command}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())