"""Local online backups of the Adalat-Pulse SQLite database.

Usage (from the project root):
    .\\.venv\\Scripts\\python.exe -m scripts.backup_db backup
    .\\.venv\\Scripts\\python.exe -m scripts.backup_db list
    .\\.venv\\Scripts\\python.exe -m scripts.backup_db restore --file data\\backups\\adalat_pulse-20261216-190000.db --yes

backup  copies the live database with the SQLite online backup API (safe while the
        server runs, WAL included), checks the copy, and keeps the newest KEEP files.
restore stop the server first. Takes a safety backup of the current database, then
        replaces it with the chosen file.
"""

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from src.database import get_db_path

BACKUP_DIR = Path("data/backups")
KEEP = 14
PREFIX = "adalat_pulse-"


def _integrity_ok(path: Path) -> bool:
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
    finally:
        conn.close()


def _copy(src_path: str, dest_path: str) -> None:
    src = sqlite3.connect(src_path, timeout=10.0)
    dest = sqlite3.connect(dest_path)
    try:
        src.backup(dest)
    finally:
        dest.close()
        src.close()


def list_backups(backup_dir: Path = BACKUP_DIR) -> list:
    return sorted(backup_dir.glob(f"{PREFIX}*.db"))


def backup(backup_dir: Path = BACKUP_DIR, keep: int = KEEP) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / f"{PREFIX}{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.db"
    _copy(get_db_path(), str(dest))
    if not _integrity_ok(dest):
        dest.unlink(missing_ok=True)
        raise RuntimeError("Backup failed the integrity check and was deleted.")
    for old in list_backups(backup_dir)[:-keep]:
        old.unlink()
    return dest


def restore(source: Path, backup_dir: Path = BACKUP_DIR) -> Path:
    if not source.is_file() or not _integrity_ok(source):
        raise RuntimeError(f"{source} is missing or fails the integrity check. Nothing was changed.")
    safety = backup(backup_dir, keep=KEEP + 1)  # never prune the file we restore from in the same call
    _copy(str(source), get_db_path())
    return safety


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Back up and restore the Adalat-Pulse database.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("backup", help=f"Create a checked backup and keep the newest {KEEP}.")
    sub.add_parser("list", help="List backups, oldest first.")
    r = sub.add_parser("restore", help="Replace the live database with a backup. Stop the server first.")
    r.add_argument("--file", required=True)
    r.add_argument("--yes", action="store_true", help="Confirm that the live database will be replaced.")
    args = parser.parse_args(argv)

    if args.cmd == "backup":
        print(f"Backup written: {backup()}")
    elif args.cmd == "list":
        for p in list_backups():
            print(f"{p}  {p.stat().st_size:,} bytes")
    elif args.cmd == "restore":
        if not args.yes:
            print("Restore replaces the live database. Stop the server, then re-run with --yes.")
            return 1
        safety = restore(Path(args.file))
        print(f"Restored {args.file}. The previous database was saved as {safety}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
