from __future__ import annotations

import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.local_firebase_server import _is_sqlite_dir_writable, _resolve_shared_data_dir


class LocalFirebaseServerPermissionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="gallus_lfs_perm_"))

    def tearDown(self) -> None:
        for root, _, files in os.walk(self.tmpdir):
            for fname in files:
                fpath = Path(root) / fname
                try:
                    os.chmod(fpath, stat.S_IREAD | stat.S_IWRITE)
                except OSError:
                    pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_is_sqlite_dir_writable_detects_writable_and_readonly_db(self) -> None:
        target = self.tmpdir / "local_backend_data"
        target.mkdir(parents=True, exist_ok=True)
        db_file = target / "stok_satis.db"
        db_file.write_bytes(b"sqlite")
        self.assertTrue(_is_sqlite_dir_writable(target))

        os.chmod(db_file, stat.S_IREAD)
        self.assertFalse(_is_sqlite_dir_writable(target))

    def test_resolve_shared_data_dir_falls_back_to_appdata_when_db_readonly(self) -> None:
        prog_data = self.tmpdir / "ProgramData"
        app_data = self.tmpdir / "AppData"
        shared_dir = prog_data / "Gallus Mama POS" / "local_backend_data"
        shared_dir.mkdir(parents=True, exist_ok=True)
        db_file = shared_dir / "stok_satis.db"
        db_file.write_bytes(b"sqlite")
        os.chmod(db_file, stat.S_IREAD)

        with mock.patch.dict(os.environ, {"PROGRAMDATA": str(prog_data), "APPDATA": str(app_data)}), \
             mock.patch("scripts.local_firebase_server._grant_windows_users_modify"):
            resolved = _resolve_shared_data_dir()

        self.assertEqual(resolved, app_data / "Gallus Mama POS" / "local_backend_data")
        self.assertTrue(resolved.is_dir())


if __name__ == "__main__":
    unittest.main()
