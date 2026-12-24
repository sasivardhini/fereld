"""Deleting or reading by name never crosses into another organization's rows."""

import unittest

from control_plane.database import Database
from tests._isolated_db import IsolatedDatabaseTestCase


class DatabaseIsolationTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.a = Database.create_organization("a")["org_id"]
        self.b = Database.create_organization("b")["org_id"]

    def test_organizations_are_unique_by_name(self):
        self.assertEqual(Database.create_organization("a")["org_id"], self.a)

    def test_volume_keeps_its_first_owner(self):
        self.assertEqual(Database.claim_volume("data", self.a), self.a)
        self.assertEqual(Database.claim_volume("data", self.b), self.a)
        self.assertEqual(Database.get_volume_owner("data"), self.a)
        self.assertIsNone(Database.get_volume_owner("other"))

    def test_secret_delete_is_scoped(self):
        for org in (self.a, self.b):
            Database.save_secret("token", {"KEY": org}, org_id=org)
        self.assertTrue(Database.delete_secret("token", org_id=self.a))
        self.assertFalse(Database.delete_secret("token", org_id=self.a))
        self.assertIsNone(Database.get_secret("token", org_id=self.a))
        self.assertIsNotNone(Database.get_secret("token", org_id=self.b))

    def test_artifact_reads_and_deletes_are_scoped(self):
        Database.save_artifact("model", "v1", {"files": []}, 10, org_id=self.a)
        self.assertIsNone(Database.get_artifact("model", "v1", org_id=self.b))
        self.assertIsNone(Database.get_artifact("model", "latest", org_id=self.b))
        Database.delete_artifact("model", "v1", org_id=self.b)
        Database.delete_artifact("model", org_id=self.b)
        self.assertEqual(Database.get_artifact("model", "latest", org_id=self.a)["version"], "v1")
        self.assertEqual(Database.list_artifacts(self.b), [])
        Database.delete_artifact("model", "v1", org_id=self.a)
        self.assertEqual(Database.list_artifacts(), [])

    def test_blob_is_visible_only_to_organizations_that_uploaded_it(self):
        Database.save_artifact_blob("ab" * 32, 5, "/blobs/ab", self.a)
        self.assertIsNone(Database.get_artifact_blob("ab" * 32, self.b))
        Database.save_artifact_blob("ab" * 32, 5, "/blobs/ab", self.b)
        self.assertEqual(Database.get_artifact_blob("ab" * 32, self.b)["size_bytes"], 5)

    def test_revoked_key_stops_working(self):
        key = Database.create_api_key("ci", role="member", org_id=self.a)
        self.assertEqual(Database.validate_token(key["token"])["org_id"], self.a)
        self.assertNotIn(key["token"], str(Database.list_api_keys(self.a)))
        Database.revoke_api_key(key["key_id"])
        self.assertIsNone(Database.validate_token(key["token"]))


if __name__ == "__main__":
    unittest.main()
