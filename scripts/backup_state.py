"""Create a checked SQLite snapshot in a private directory chosen by the operator."""

import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import time


def verify(db):
    if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
        raise ValueError("The database failed SQLite integrity validation.")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("The database has invalid foreign-key references.")


def snapshot(source, destination):
    source = source.resolve(strict=True)
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Choose a new destination file for the backup.")
    fd, name = tempfile.mkstemp(prefix=".sqlite-backup-", dir=destination.parent)
    staged = Path(name)
    os.close(fd)
    deadline = time.monotonic() + 60

    def progress(*_):
        if time.monotonic() >= deadline:
            raise TimeoutError("SQLite backup did not finish within 60 seconds.")

    try:
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=3)) as original, \
                closing(sqlite3.connect(staged, timeout=3)) as backup:
            original.execute("PRAGMA query_only=ON")
            original.backup(backup, pages=128, progress=progress, sleep=0.1)
            verify(backup)
        # The staged file and destination are on the same volume. Publishing must never overwrite an older snapshot.
        if os.name == "nt":
            staged.rename(destination)
        else:
            os.link(staged, destination)
    finally:
        staged.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path, help="New file in an existing private, encrypted location")
    args = parser.parse_args()
    try:
        snapshot(args.source, args.destination)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"Backup failed: {error}\n")
    print("SQLite backup saved and validated.")


if __name__ == "__main__":
    main()
