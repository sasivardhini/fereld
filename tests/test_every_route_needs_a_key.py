"""Every address of the server checks a key, unless it is on the reviewed list."""
import gc
import unittest

from fastapi.routing import APIRoute, APIWebSocketRoute

import control_plane.main  # noqa: F401  (registers every route)

# Add a path here only after checking how it protects itself.
OPEN = {
    "/": "sign-in page",
    "/app": "sign-in page",
    "/dashboard": "sign-in page",
    "/health/live": "says only that the server runs",
    "/health/ready": "says only that the server is ready",
    "/metrics": "its own token",
    "/.well-known/acme-challenge/{token}": "certificate checks need it open",
    "/web/{app_name}/{function_name}": "the owner of the app chooses",
    "/web/{app_name}/{function_name}/{subpath:path}": "the owner of the app chooses",
    "/v1/billing/webhook/stripe": "signature",
    "/v1/hosting/webhooks/github": "signature",
    "/v1/hosting/webhooks/gitlab": "shared token",
    "/v1/security/workers/enroll": "single-use invitation",
    "/v1/tasks/{task_id}/stream": "checks the key in the handshake",
    "/ws/shell": "checks the key in the handshake",
    "/ws/worker": "checks the worker credential in the handshake",
}


def checks_a_key(dependant) -> bool:
    return any(getattr(part.call, "__module__", "") == "control_plane.auth" or checks_a_key(part) for part in dependant.dependencies)


class RouteTests(unittest.TestCase):
    def test_every_route_checks_a_key_or_is_reviewed(self):
        routes = [route for route in gc.get_objects() if type(route) in (APIRoute, APIWebSocketRoute)
                  and route.endpoint.__module__.startswith("control_plane.")]
        self.assertGreater(len({route.path for route in routes}), 100)
        unprotected = {route.path for route in routes if not checks_a_key(route.dependant)}
        self.assertEqual(unprotected - set(OPEN), set(), "these addresses answer without a key")
        self.assertEqual(set(OPEN) - unprotected, set(), "these are protected now, so take them off the list")


if __name__ == "__main__":
    unittest.main()
