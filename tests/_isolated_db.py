import os
import tempfile
import unittest
from pathlib import Path

from control_plane import config
from control_plane.database import init_db


class IsolatedDatabaseTestCase(unittest.TestCase):
    """Each test gets its own SQLite database."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_db_url = os.environ.pop("FERELD_DATABASE_URL", None)
        self._prev_db_path = config.DB_PATH
        config.DB_PATH = Path(self._tmp.name) / "test_gates.db"
        self.addCleanup(self._restore_database_config)
        init_db()

    def _restore_database_config(self):
        config.DB_PATH = self._prev_db_path
        if self._prev_db_url is not None:
            os.environ["FERELD_DATABASE_URL"] = self._prev_db_url
        self._tmp.cleanup()
