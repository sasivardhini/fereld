import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from control_plane.git_source import checked_git_ref, checked_git_url, git_protocols
from control_plane.hosting import HostingPlatform


def connection(app):
    conn = MagicMock()
    conn.cursor.return_value.fetchone.return_value = app
    return conn


class GitSourceTests(unittest.TestCase):
    def test_accepts_ordinary_addresses_and_refs(self):
        for url in ("https://github.com/org/web-api", "https://git.internal:8443/org/repo.git", "ssh://git@host/repo.git", "git@github.com:org/repo.git"):
            self.assertEqual(checked_git_url(url), url)
        for ref in ("main", "feature/a-b_1.2", "v1.0.0", "dependabot/npm/@types/node-1", "a" * 40):
            self.assertEqual(checked_git_ref(ref), ref)

    def test_refuses_options_local_paths_and_other_transports(self):
        for url in ("--upload-pack=id", "-x", "/etc", "file:///etc", "ext::sh -c id", "https://-x/a", "ssh://-oProxyCommand=id/x", "git@-x:a", "https://a/b\n--x", "", None):
            with self.subTest(url=url), self.assertRaises(ValueError):
                checked_git_url(url)
        for ref in ("--upload-pack=id", "-b", "a b", "a..b", "a\n-b", "", None, "a" * 256):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                checked_git_ref(ref)

    def test_local_paths_need_the_setting(self):
        with patch.dict(os.environ, {"FERELD_ALLOW_LOCAL_GIT": "1"}):
            self.assertEqual(checked_git_url("/srv/repo"), "/srv/repo")
            self.assertTrue(git_protocols().endswith(":file"))
        self.assertNotIn("file", git_protocols())

    def test_an_app_is_refused_before_it_is_saved(self):
        with patch("control_plane.hosting.db_transaction") as transaction:
            for fields in ({"git_url": "--upload-pack=id"}, {"git_url": "/etc"}, {"git_branch": "--upload-pack=id"}):
                with self.subTest(fields=fields), self.assertRaises(ValueError):
                    HostingPlatform.create_app("org", "p", "e", "app", **fields)
            transaction.assert_not_called()

    def test_a_branch_saved_by_an_older_version_cannot_run_a_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, marker = Path(tmp) / "repo", Path(tmp) / "ran"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                            "commit", "-q", "--allow-empty", "-m", "x"], check=True)
            bad = f"--upload-pack=touch {marker};false"
            app = {"app_id": "a", "name": "n", "git_url": str(repo), "git_branch": bad}
            for payload in ({"app_id": "a"}, {"app_id": "a", "branch": bad}, {"app_id": "a", "commit_sha": bad}):
                with self.subTest(payload=payload), patch.dict(os.environ, {"FERELD_ALLOW_LOCAL_GIT": "1"}), \
                        patch("control_plane.hosting_webhooks.get_db", return_value=connection(app)), \
                        patch("control_plane.database.Database.get_secret", return_value={}):
                    with self.assertRaisesRegex(ValueError, "Invalid git branch"):
                        HostingPlatform.execute_webhook_deploy_task(payload, "org")
                    self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
