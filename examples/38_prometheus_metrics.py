"""
Example 38: Prometheus & OpenTelemetry Metrics Engine (/metrics)

Demonstrates querying and validating the standard Prometheus exposition metrics
endpoint for scraping task latency percentiles, worker GPU VRAM gauges,
active container capacities, and cloud cost-savings counters into Prometheus & Grafana.
"""

import urllib.request
import openmodal
from openmodal.config import config

if __name__ == "__main__":
    print("=" * 70)
    print("📊 OpenModal: Prometheus & OpenTelemetry Metrics Verification")
    print("=" * 70)

    # 1. Fetch raw Prometheus metrics from Control Plane
    url = f"{config.control_plane_url}/metrics"
    print(f"\n👉 1. Scraping Prometheus endpoint at {url}...")

    req = urllib.request.Request(url, headers={"User-Agent": "Prometheus/2.50.0"})
    with urllib.request.urlopen(req, timeout=5) as res:
        content_type = res.headers.get("Content-Type", "")
        raw_metrics = res.read().decode("utf-8")

        print(f"✔ Content-Type: {content_type}")
        assert "text/plain" in content_type
        assert "version=0.0.4" in content_type

    # 2. Parse and validate Prometheus metric exposition lines
    print("\n👉 2. Parsing metric families and gauge/counter values...")
    parsed_metrics = {}
    for line in raw_metrics.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "}" in line:
            idx = line.rfind("}")
            m_name = line[:idx+1].strip()
            m_val = line[idx+1:].strip()
        else:
            parts = line.rsplit(" ", 1)
            m_name, m_val = parts[0].strip(), parts[1].strip()
        parsed_metrics[m_name] = float(m_val)

    print(f"✔ Successfully parsed {len(parsed_metrics)} unique Prometheus time-series metrics.")

    # Check essential metrics exist
    essential_prefixes = [
        "openmodal_tasks_total",
        "openmodal_task_duration_seconds",
        "openmodal_workers_active",
        "openmodal_worker_active_containers",
        "openmodal_worker_max_containers",
        "openmodal_cost_savings_dollars_total",
        "openmodal_workflows_total"
    ]

    for prefix in essential_prefixes:
        matching = [k for k in parsed_metrics if k.startswith(prefix)]
        assert len(matching) > 0, f"Expected metric starting with '{prefix}' in /metrics"
        print(f"  • Found: {matching[0]} = {parsed_metrics[matching[0]]}")

    # 3. Verify task duration percentiles
    p50_key = 'openmodal_task_duration_seconds{quantile="0.5"}'
    p95_key = 'openmodal_task_duration_seconds{quantile="0.95"}'
    p99_key = 'openmodal_task_duration_seconds{quantile="0.99"}'
    assert p50_key in parsed_metrics
    assert p95_key in parsed_metrics
    assert p99_key in parsed_metrics
    print(f"\n✔ Latency Percentiles Verified: p50={parsed_metrics[p50_key]}s, p95={parsed_metrics[p95_key]}s, p99={parsed_metrics[p99_key]}s")

    print("\n🎉 Example 38 (Prometheus & OpenTelemetry Metrics Engine) PASSED successfully!")
