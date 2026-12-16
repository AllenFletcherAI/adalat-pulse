"""Backup and restore round trip for scripts/backup_db.py."""

from scripts.backup_db import backup, list_backups, restore
from src.database import get_connection


def _count_operators() -> int:
    with get_connection() as conn:
        return conn.execute("SELECT COUNT(*) FROM operators").fetchone()[0]


def _add_operator(name: str) -> None:
    conn = get_connection()
    conn.execute(
        "INSERT INTO operators (name, token_sha256, role, states) VALUES (?, ?, 'operator', 'DL')",
        (name, name * 8),
    )
    conn.commit()
    conn.close()


def test_backup_restore_round_trip(tmp_path):
    backups = tmp_path / "backups"
    _add_operator("before")
    first = backup(backups)
    assert first.exists() and _count_operators() == 1

    _add_operator("after")
    assert _count_operators() == 2

    safety = restore(first, backups)
    assert _count_operators() == 1, "restore must bring back the backed-up state"
    assert safety.exists(), "restore must keep a safety copy of the replaced database"


def test_backup_keeps_only_newest(tmp_path):
    backups = tmp_path / "backups"
    for _ in range(4):
        backup(backups, keep=2)
    assert len(list_backups(backups)) == 2


def test_restore_rejects_corrupt_file(tmp_path):
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a database")
    _add_operator("keep")
    try:
        restore(bad, tmp_path / "backups")
        raise AssertionError("restore accepted a corrupt file")
    except Exception as exc:
        assert "integrity" in str(exc) or "not a database" in str(exc)
    assert _count_operators() == 1
