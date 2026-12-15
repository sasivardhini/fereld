"""FastAPI + PostgreSQL Fereld web endpoint example."""
import os
import fereld

app = fereld.App("fastapi-postgres-example")


@app.function(cpu=1.0, memory="512MiB")
@fereld.web_endpoint(method="GET")
def health():
    return {
        "status": "ok",
        "database_configured": bool(os.getenv("DATABASE_URL")),
    }


if __name__ == "__main__":
    print(app.run_remote(health))
