"""Credential storage migration and revocation tests."""
from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from control_plane import config
from control_plane.database import Database, get_db, init_db


class CredentialStorageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_patch = patch.object(config, "DB_PATH", Path(tmp.name) / "credentials.db")
        db_patch.start()
        self.addCleanup(db_patch.stop)
        init_db()

    def test_new_key_stored_as_digest_and_usable(self):
        key = Database.create_api_key("automation")
        with closing(get_db()) as conn:
            stored = conn.execute("SELECT token FROM api_keys WHERE key_id = ?", (key["key_id"],)).fetchone()["token"]
        self.assertTrue(stored.startswith("sha256:"))
        self.assertNotEqual(stored, key["token"])
        self.assertEqual(Database.validate_token(key["token"])["key_id"], key["key_id"])
        self.assertIsNone(Database.validate_token(stored))
        self.assertEqual(next(k for k in Database.list_api_keys() if k["key_id"] == key["key_id"])["token_masked"], "***")

    def test_legacy_token_migrates_without_changing_client_credentials(self):
        token = "om-legacy-test-value"
        with closing(get_db()) as conn, conn:
            conn.execute("INSERT INTO api_keys VALUES (?, ?, ?, ?, ?, ?)", ("legacy-key", "default-org", "legacy", token, "member", 1))
        init_db()
        init_db()
        self.assertEqual(Database.validate_token(token)["key_id"], "legacy-key")
        with closing(get_db()) as conn:
            self.assertNotEqual(conn.execute("SELECT token FROM api_keys WHERE key_id = 'legacy-key'").fetchone()["token"], token)

    def test_legacy_plaintext_token_hashed_at_startup_before_first_use(self):
        token = "om-legacy-unused-value"
        with closing(get_db()) as conn, conn:
            conn.execute("INSERT INTO api_keys VALUES (?, ?, ?, ?, ?, ?)", ("legacy-unused", "default-org", "legacy", token, "member", 1))
        init_db()
        with closing(get_db()) as conn:
            stored = conn.execute("SELECT token FROM api_keys WHERE key_id = 'legacy-unused'").fetchone()["token"]
        self.assertTrue(stored.startswith("sha256:"))
        self.assertEqual(Database.validate_token(token)["key_id"], "legacy-unused")

    def test_list_secrets_reads_encrypted_rows(self):
        Database.save_secret("db", {"PASSWORD": "pw-value"})
        listed = Database.list_secrets("default-org")
        self.assertEqual(listed[0]["keys"], ["PASSWORD"])
        self.assertNotIn("pw-value", repr(listed))

    def test_master_key_rotation_with_previous_key_and_startup_reencryption(self):
        import os
        with patch.dict(os.environ, {"FERELD_MASTER_KEY": "old-master"}):
            Database.save_secret("db", {"PASSWORD": "pw-value"})
        with closing(get_db()) as conn, conn:
            conn.execute("INSERT INTO secrets VALUES ('default-org', 'legacy', '{\"K\": \"plain\"}', 0, 0)")
        with patch.dict(os.environ, {"FERELD_MASTER_KEY": "new-master", "FERELD_MASTER_KEY_PREVIOUS": "old-master"}):
            self.assertEqual(Database.get_secret("db"), {"PASSWORD": "pw-value"})
            init_db()
        with patch.dict(os.environ, {"FERELD_MASTER_KEY": "new-master", "FERELD_MASTER_KEY_PREVIOUS": ""}):
            self.assertEqual(Database.get_secret("db"), {"PASSWORD": "pw-value"})
            self.assertEqual(Database.get_secret("legacy"), {"K": "plain"})
        with closing(get_db()) as conn:
            rows = [r["env_vars_json"] for r in conn.execute("SELECT env_vars_json FROM secrets")]
        self.assertTrue(all(r.startswith("enc_v1:") for r in rows))

    def test_lost_master_key_is_a_clear_error_and_leaves_ciphertext_untouched(self):
        import os
        from control_plane.security import SecretDecryptionError
        with patch.dict(os.environ, {"FERELD_MASTER_KEY": "real-master"}):
            Database.save_secret("db", {"PASSWORD": "pw-value"})
        with closing(get_db()) as conn:
            before = conn.execute("SELECT env_vars_json FROM secrets").fetchone()["env_vars_json"]
        with patch.dict(os.environ, {"FERELD_MASTER_KEY": "wrong-master"}):
            init_db()
            with self.assertRaises(SecretDecryptionError) as ctx:
                Database.get_secret("db")
            self.assertIn("FERELD_MASTER_KEY", str(ctx.exception))
            self.assertIsNone(Database.list_secrets("default-org")[0]["keys"])
        with closing(get_db()) as conn:
            self.assertEqual(conn.execute("SELECT env_vars_json FROM secrets").fetchone()["env_vars_json"], before)
        with patch.dict(os.environ, {"FERELD_MASTER_KEY": "real-master"}):
            self.assertEqual(Database.get_secret("db"), {"PASSWORD": "pw-value"})

    def test_revocation_by_id_and_token(self):
        for by_token in (False, True):
            key = Database.create_api_key("temporary")
            self.assertTrue(Database.revoke_api_key(key["token"] if by_token else key["key_id"]))
            self.assertIsNone(Database.validate_token(key["token"]))

    def test_previous_root_key_not_accepted_after_rotation(self):
        with patch.object(config, "ADMIN_API_KEY", "root-original-test-secret"):
            init_db()
            self.assertIsNotNone(Database.validate_token("root-original-test-secret"))
        with patch.object(config, "ADMIN_API_KEY", "root-replacement-test-secret"):
            self.assertIsNone(Database.validate_token("root-original-test-secret"))
            self.assertIsNotNone(Database.validate_token("root-replacement-test-secret"))
            init_db()
            self.assertFalse(Database.revoke_api_key("key-root"))
            self.assertIsNone(Database.validate_token("root-original-test-secret"))


if __name__ == "__main__":
    unittest.main()
