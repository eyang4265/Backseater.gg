"""Back up runtime data: consistent SQLite copies plus state files, never secrets.

Usage: backup.py DATA_DIR BACKUP_DIR
"""

import gzip
import os
import re
import shutil
import sqlite3
import sys
import tarfile
import time
import urllib.request
from contextlib import closing
from pathlib import Path

KEEP = 7
STAMP = re.compile(r"\d{8}T\d{6}Z")
SKIP_NAMES = {"secrets.json"}
SKIP_SUFFIXES = (".sqlite", "-wal", "-shm", "-journal", ".tmp", ".migrating")


def copy_database(source_path: Path, target_path: Path) -> None:
    """Copy one live database, check the copy, then compress it."""
    raw = target_path.with_suffix(".raw")
    with closing(sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)) as source, \
            closing(sqlite3.connect(str(raw))) as target:
        wal = source.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        # In WAL mode one pass is a consistent snapshot that never blocks the bot.
        # Otherwise copy in small steps so the bot can write between them.
        source.backup(target, pages=-1 if wal else 2000, sleep=0.05)
        result = target.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise RuntimeError(f"copy of {source_path.name} failed its check: {result}")
    with raw.open("rb") as reader, gzip.open(target_path, "wb", 6) as writer:
        shutil.copyfileobj(reader, writer, 1024 * 1024)
    raw.unlink()


def upload(path: Path, name: str, base_url: str) -> None:
    """PUT one file to a write-only HTTPS location."""
    if not base_url.startswith("https://"):
        raise ValueError("the upload URL must use https")
    with path.open("rb") as body:
        request = urllib.request.Request(
            base_url.rstrip("/") + "/" + name, data=body, method="PUT",
            headers={"Content-Length": str(path.stat().st_size),
                     "Content-Type": "application/octet-stream"},
        )
        with urllib.request.urlopen(request, timeout=300):
            pass


def upload_url() -> str:
    """Read the optional upload URL that systemd hands over."""
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    path = Path(directory, "backup_upload_url") if directory else None
    return path.read_text(encoding="utf-8").strip() if path and path.exists() else ""


def run(data: Path, backups: Path) -> Path:
    """Create one complete backup folder, then remove all but the newest ones."""
    backups.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    partial, final = backups / f"partial-{stamp}", backups / stamp
    partial.mkdir(mode=0o700)
    databases = sorted(data.glob("*.sqlite"))
    if not databases:
        raise RuntimeError(f"no database found in {data}")
    for database in databases:
        copy_database(database, partial / f"{database.name}.gz")
    # State files are replaced whole, so each one is always read complete.
    with tarfile.open(partial / "state.tar.gz", "w:gz") as archive:
        for path in sorted(data.rglob("*")):
            if path.is_file() and path.name not in SKIP_NAMES \
                    and not path.name.endswith(SKIP_SUFFIXES):
                archive.add(path, arcname=str(path.relative_to(data)))
    partial.rename(final)
    complete = sorted(p for p in backups.iterdir() if STAMP.fullmatch(p.name))
    for old in complete[:-KEEP]:
        shutil.rmtree(old)
    return final


def main() -> None:
    os.umask(0o077)
    final = run(Path(sys.argv[1]), Path(sys.argv[2]))
    print(f"Backup complete: {final}")
    base_url = upload_url()
    for path in sorted(final.iterdir()) if base_url else ():
        upload(path, f"{final.name}-{path.name}", base_url)
        print(f"Uploaded {path.name}")


if __name__ == "__main__":
    main()
