"""Inspect the controller without changing capacity or enabling paid resources."""
import json

from fereld.cli import api_request


if __name__ == "__main__":
    print(json.dumps(api_request("/v1/autoscaler/status"), indent=2))
