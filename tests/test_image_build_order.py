import sys
import unittest

from fereld.image import Image


class ImageBuildOrderTests(unittest.TestCase):
    def _run_lines(self, image):
        return [line for line in image.to_dockerfile().splitlines() if not line.startswith("FROM")]

    def test_steps_render_in_call_order(self):
        image = (
            Image.debian_slim()
            .apt_install("git")
            .pip_install("requests")
            .run_commands("python -c 'import requests'")
            .env({"MODE": "prod"})
            .pip_install("numpy")
        )
        lines = self._run_lines(image)
        self.assertIn("apt-get install", lines[0])
        self.assertEqual(lines[1], "RUN pip install --no-cache-dir requests")
        self.assertEqual(lines[2], "RUN python -c 'import requests'")
        self.assertEqual(lines[3], 'ENV MODE="prod"')
        self.assertEqual(lines[4], "RUN pip install --no-cache-dir numpy")

    def test_command_before_pip_stays_before(self):
        lines = self._run_lines(Image.debian_slim().run_commands("echo first").pip_install("six"))
        self.assertEqual(lines, ["RUN echo first", "RUN pip install --no-cache-dir six"])

    def test_order_changes_tag(self):
        a = Image.debian_slim().pip_install("six").run_commands("echo hi")
        b = Image.debian_slim().run_commands("echo hi").pip_install("six")
        self.assertNotEqual(a.tag, b.tag)
        self.assertEqual(a.tag, Image.debian_slim().pip_install("six").run_commands("echo hi").tag)

    def test_version_specifiers_are_shell_quoted(self):
        dockerfile = Image.debian_slim().pip_install("torch>=2.0").to_dockerfile()
        self.assertIn("'torch>=2.0'", dockerfile)

    def test_builder_is_immutable_and_views_work(self):
        base = Image.debian_slim().pip_install("six")
        base.run_commands("echo x")
        self.assertEqual(base.commands, [])
        self.assertEqual(base.pip_packages, ["six"])
        self.assertEqual(Image.debian_slim().tag, f"python:{sys.version_info.major}.{sys.version_info.minor}-slim")

    def test_constructor_arguments_still_supported(self):
        image = Image(pip_packages=["six"], apt_packages=["git"], commands=["echo x"], env_vars={"A": "1"})
        lines = self._run_lines(image)
        self.assertIn("apt-get", lines[0])
        self.assertIn("six", lines[1])
        self.assertEqual(lines[2], "RUN echo x")
        self.assertEqual(image.env_vars, {"A": "1"})

    def test_run_function_adds_cloudpickle_once(self):
        def bake():
            return 1
        image = Image.debian_slim().pip_install("cloudpickle").run_function(bake)
        self.assertEqual(image.pip_packages.count("cloudpickle"), 1)
        self.assertEqual(len(image.build_functions), 1)


if __name__ == "__main__":
    unittest.main()
