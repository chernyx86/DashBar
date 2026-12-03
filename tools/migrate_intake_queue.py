"""Copy a SQLite queue backup into a dedicated DashBar PostgreSQL database."""

import argparse
import hashlib
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import PostgresStore


DOCUMENT_COLUMNS = "id, digest, name, source, data, reviewed, created_at"


def migrate(source, store):
    uri = Path(source).resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as sqlite, store.connect() as postgres:
        sqlite.execute("BEGIN")
        if sqlite.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Исходная копия SQLite не прошла проверку целостности.")
        postgres.execute("LOCK TABLE documents, seen IN SHARE ROW EXCLUSIVE MODE")
        inserted = total = 0
        highest_id = 0
        for row in sqlite.execute(f"SELECT {DOCUMENT_COLUMNS} FROM documents ORDER BY id"):
            ident, digest, name, _, data, reviewed, _ = row
            if hashlib.sha256(store.cipher.decrypt(data)).hexdigest() != digest or reviewed not in (0, 1):
                raise ValueError(f"Документ {ident} не прошёл контрольную сверку.")
            store.cipher.decrypt(name).decode()
            existing = postgres.execute(
                f"SELECT {DOCUMENT_COLUMNS} FROM documents WHERE id=%s OR digest=%s",
                (ident, digest),
            ).fetchall()
            if existing and (len(existing) != 1 or tuple(existing[0].values()) != row):
                raise ValueError(f"Документ {ident} конфликтует с записью PostgreSQL.")
            if not existing:
                postgres.execute(
                    f"INSERT INTO documents ({DOCUMENT_COLUMNS}) OVERRIDING SYSTEM VALUE "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)", row,
                )
                inserted += 1
            highest_id = ident
            total += 1
        marks = postgres.cursor()
        marks.executemany("INSERT INTO seen VALUES (%s, %s) ON CONFLICT DO NOTHING",
                          sqlite.execute("SELECT source, external_id FROM seen"))
        if inserted:
            next_id = max(highest_id, postgres.execute(
                "SELECT max(id) AS id FROM documents"
            ).fetchone()["id"]) + 1
            postgres.execute(f"ALTER TABLE documents ALTER COLUMN id RESTART WITH {next_id}")
            postgres.execute("INSERT INTO audit (action, target) VALUES (%s, %s)",
                             ("migrate_sqlite_queue", str(inserted)))
        return total, inserted, marks.rowcount


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="Path to a consistent SQLite backup")
    args = parser.parse_args()
    store = PostgresStore(os.environ["BM_POSTGRES_DSN"], Fernet(os.environ["BM_ENCRYPTION_KEY"]))
    total, inserted, marks = migrate(args.source, store)
    print(f"Documents verified: {total}; inserted: {inserted}; new deduplication marks: {marks}")


if __name__ == "__main__":
    main()
