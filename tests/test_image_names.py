import subprocess
import unittest
from unittest.mock import patch

from control_plane.hosting import HostingPlatform
from control_plane.hosting_containers import ContainerOps, checked_image_ref

DIGEST = "sha256:" + "a" * 64


class ImageNameTests(unittest.TestCase):
    def test_accepts_real_references(self):
        for ref in ("alpine", "python:3.12-slim", "localhost:5000/team/app:v1.2_3", f"ghcr.io/a/b@{DIGEST}", DIGEST):
            self.assertEqual(checked_image_ref(ref), ref)

    def test_docker_is_never_called_with_an_option_as_the_image(self):
        for ref in ("--privileged", "-v/:/host@x", "--privileged@x", "", "a b", "alpine\n--privileged", None):
            with self.subTest(ref=ref), patch("control_plane.hosting_containers.subprocess.run") as run:
                for call in (
                    lambda ref=ref: ContainerOps._run_docker_container("c", ref, 80),
                    lambda ref=ref: ContainerOps.ensure_image(ref),
                    lambda ref=ref: ContainerOps.resolve_oci_image_digest(ref),
                    lambda ref=ref: ContainerOps._immutable_image_ref(ref, DIGEST),
                ):
                    self.assertRaises(ValueError, call)
                run.assert_not_called()

    def test_a_digest_cannot_be_an_option(self):
        with self.assertRaises(ValueError):
            ContainerOps._immutable_image_ref("alpine", "--privileged@x")

    def test_a_deployment_is_refused_before_it_is_recorded(self):
        with patch("control_plane.hosting_deploy.db_transaction") as transaction:
            for tag, digest in (("--privileged", DIGEST), ("alpine", "--privileged@x")):
                with self.subTest(tag=tag, digest=digest), self.assertRaises(ValueError):
                    HostingPlatform.deploy_app("app", "org", "abc", tag, image_digest=digest)
            transaction.assert_not_called()

    def test_a_valid_image_still_runs(self):
        done = subprocess.CompletedProcess([], 0, "127.0.0.1:5000\n", "")
        with patch("control_plane.hosting_containers.subprocess.run", return_value=done) as run, \
                patch("control_plane.hosting_containers.shutil.which", return_value="docker"):
            self.assertEqual(ContainerOps._run_docker_container("c", "alpine:3", 80), {"ok": True, "host_port": 5000})
        self.assertEqual(run.call_args_list[0].args[0][-1], "alpine:3")


if __name__ == "__main__":
    unittest.main()
