"""Backup copies are consistent, restorable, limited, and free of secrets."""

import gzip
import importlib.util
import sqlite3
import tarfile
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backup.py"
spec = importlib.util.spec_from_file_location("backup_script", SCRIPT)
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)


class BackupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.data = self.root / "data"
        (self.data / "worlds_stats").mkdir(parents=True)
        (self.data / "accounts.json").write_text('{"a": 1}')
        (self.data / "worlds_stats" / "one.json").write_text("{}")
        (self.data / "secrets.json").write_text('{"discord_token": "never"}')
        (self.data / "accounts.json.tmp").write_text("half")

    def fill(self, mode):
        with closing(sqlite3.connect(self.data / "matches.sqlite")) as db:
            db.execute(f"PRAGMA journal_mode={mode}")
            db.execute("CREATE TABLE matches (id INTEGER PRIMARY KEY, payload TEXT)")
            db.executemany("INSERT INTO matches (payload) VALUES (?)", [("x" * 900,)] * 3000)
            db.commit()

    def restore(self, folder):
        target = self.root / "restored.sqlite"
        target.write_bytes(gzip.decompress((folder / "matches.sqlite.gz").read_bytes()))
        with closing(sqlite3.connect(target)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            return db.execute("SELECT COUNT(*) FROM matches").fetchone()[0]

    def test_backup_restores_while_another_connection_is_open(self):
        for mode in ("DELETE", "WAL"):
            with self.subTest(mode=mode):
                for old in self.data.glob("matches.sqlite*"):
                    old.unlink()
                self.fill(mode)
                with closing(sqlite3.connect(self.data / "matches.sqlite")) as live:
                    # Leaves a committed row in the WAL file, not the main file.
                    live.execute("INSERT INTO matches (payload) VALUES ('new')")
                    live.commit()
                    folder = backup.run(self.data, self.root / mode)
                self.assertEqual(self.restore(folder), 3001)

    def test_state_archive_has_state_but_no_secrets_or_partial_files(self):
        self.fill("DELETE")
        folder = backup.run(self.data, self.root / "out")
        with tarfile.open(folder / "state.tar.gz") as archive:
            self.assertEqual(set(archive.getnames()), {"accounts.json", "worlds_stats/one.json"})

    def test_only_the_newest_seven_are_kept_and_other_folders_are_left_alone(self):
        self.fill("DELETE")
        out = self.root / "out"
        for day in range(1, 10):
            (out / f"202601{day:02d}T000000Z").mkdir(parents=True)
        (out / "old-json").mkdir()
        final = backup.run(self.data, out)
        names = sorted(path.name for path in out.iterdir())
        self.assertEqual(len(names), 8)
        self.assertIn("old-json", names)
        self.assertIn(final.name, names)

    def test_missing_database_fails_instead_of_making_an_empty_backup(self):
        with self.assertRaises(RuntimeError):
            backup.run(self.data, self.root / "out")

    def test_upload_uses_put_and_requires_https(self):
        path = self.data / "accounts.json"
        opened = MagicMock()
        with patch.object(backup.urllib.request, "urlopen", return_value=opened) as urlopen:
            backup.upload(path, "name.gz", "https://example.test/o/")
        request = urlopen.call_args.args[0]
        self.assertEqual((request.method, request.full_url), ("PUT", "https://example.test/o/name.gz"))
        self.assertEqual(request.get_header("Content-length"), str(path.stat().st_size))
        with self.assertRaises(ValueError):
            backup.upload(path, "name.gz", "http://example.test/o/")


if __name__ == "__main__":
    unittest.main()
