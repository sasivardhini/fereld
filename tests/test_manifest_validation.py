"""Every rule in the manifest schema rejects bad input with a message that names the service."""

import unittest

import yaml

from control_plane.manifest_schema import duration_ns, memory_bytes, parse_manifest, plan_manifest


def manifest(service=None, **extra):
    return yaml.safe_dump({"version": "1", "name": "demo", "services": {"web": {"image": "nginx", **(service or {})}, **extra}})


class ManifestValidationTests(unittest.TestCase):
    def test_rejected_service_settings(self):
        cases = [
            ({"env": ["A=1"]}, "env must be a mapping"),
            ({"env": {"1BAD": "x"}}, "not a valid environment variable name"),
            ({"env": {"A": {"nested": 1}}}, "must be a string, number or boolean"),
            ({"env": {"A": "x-${services.db.uri}"}}, "must be the whole value"),
            ({"env": {"A": "${services.db.uri}"}}, "not a managed"),
            ({"secrets": "token"}, "secrets must be a list"),
            ({"secrets": [{"keys": ["A"]}]}, "require a 'name'"),
            ({"secrets": [{"name": "s", "keys": []}]}, "non-empty list"),
            ({"secrets": [{"name": "s", "value": "x"}]}, "unsupported fields"),
            ({"volumes": "data"}, "volumes must be a list"),
            ({"volumes": ["data:/data"]}, "must be mappings"),
            ({"volumes": [{"bind": "/etc", "target": "/etc"}]}, "not allowed"),
            ({"volumes": [{"volume": "../x", "target": "/data"}]}, "must match"),
            ({"volumes": [{"volume": "data", "target": "/a/../etc"}]}, "absolute container path"),
            ({"volumes": [{"volume": "a", "target": "/d"}, {"volume": "b", "target": "/d"}]}, "two volumes"),
            ({"volumes": [{"volume": "a", "target": "/d", "read_only": "yes"}]}, "must be a boolean"),
            ({"command": "  "}, "must not be empty"),
            ({"command": "echo 'open"}, "not a valid shell-style command"),
            ({"command": [True]}, "string or a non-empty list"),
            ({"working_dir": "srv"}, "absolute container path"),
            ({"user": "root; id"}, "must look like"),
            ({"healthcheck": {"interval": "5s"}}, "with a 'test'"),
            ({"healthcheck": {"test": "true", "every": "5s"}}, "unsupported fields"),
            ({"healthcheck": {"test": ""}}, "must be a shell string"),
            ({"healthcheck": {"test": "true", "interval": "soon"}}, "not a duration"),
            ({"healthcheck": {"test": "true", "interval": -1}}, "must not be negative"),
            ({"healthcheck": {"test": "true", "interval": True}}, "must be a duration"),
            ({"healthcheck": {"test": "true", "retries": -1}}, "non-negative integer"),
            ({"cpu": 0}, "greater than 0"),
            ({"memory": "lots"}, "must be bytes"),
            ({"memory": "1m"}, "at least 6m"),
            ({"build": 3}, "build must be a context path"),
            ({"build": {"context": ".", "dockerfile": 3}}, "dockerfile must be a string"),
            ({"build": {"context": ".", "args": []}}, "args must be a mapping"),
            ({"port": 70000}, "port must be"),
            ({"required": "no"}, "must be a boolean"),
            ({"depends_on": "db"}, "list of names"),
            ({"template": "postgres", "engine": "ollama"}, "only one runtime selector"),
            ({"template": "postgres", "cpu": 1}, "only apply to image-based"),
        ]
        for service, message in cases:
            with self.subTest(service=service), self.assertRaisesRegex(ValueError, message):
                parse_manifest(manifest(service))

    def test_rejected_documents(self):
        cases = {
            "a: [": "Invalid YAML", "- a": "must parse to a mapping", "services: {}": "'name' is required",
            "{name: x, version: 2, services: {a: {}}}": "Unsupported manifest version",
            "{name: x, services: {}}": "1 to 100", "{name: x, services: {a: null}}": "name and a mapping",
            "{name: x, services: {a: {}}, policies: []}": "'policies' must be a mapping",
        }
        for text, message in cases.items():
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, message):
                parse_manifest(text)

    def test_plan_orders_dependencies_and_rejects_cycles(self):
        plan = plan_manifest(parse_manifest(manifest({"env": {"DB": "${services.db.uri}"}}, db={"template": "postgres"})))
        self.assertEqual(plan["order"], ["db", "web"])
        self.assertEqual(plan["data_bearing"], ["db"])
        with self.assertRaisesRegex(ValueError, "Circular dependency"):
            plan_manifest(parse_manifest(manifest({"depends_on": ["api"]}, api={"image": "x", "depends_on": ["web"]})))
        with self.assertRaisesRegex(ValueError, "unknown service"):
            plan_manifest(parse_manifest(manifest({"depends_on": ["missing"]})))

    def test_units(self):
        self.assertEqual(duration_ns("1m30s"), 90_000_000_000)
        self.assertEqual(memory_bytes("1.5g"), 1536 * 1024 ** 2)
        self.assertEqual(memory_bytes("4096"), 4096)


if __name__ == "__main__":
    unittest.main()
