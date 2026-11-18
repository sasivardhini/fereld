"""
Example 44: High-Availability (HA) Multi-Master Control Plane Clustering.
Demonstrates distributed leader election, replica heartbeat sync, and cluster node registry.
"""
import time
import json
import urllib.request
import openmodal
from openmodal.config import config

def api_call(path: str, method: str = "GET", data: dict = None):
    url = f"{config.control_plane_url}{path}"
    body = json.dumps(data).encode("utf-8") if data else None
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
            "User-Agent": "OpenModal-SDK"
        },
        method=method
    )
    with urllib.request.urlopen(req, timeout=5) as res:
        return json.loads(res.read().decode())

def main():
    print("=" * 70)
    print("⚡ OpenModal Example 44: High-Availability (HA) Control Plane Clustering")
    print("=" * 70)

    # 1. Fetch HA status
    print("🔍 Inspecting Control Plane HA Clustering Status...")
    status = api_call("/v1/cluster/ha/status")
    print(f"  • Cluster State:      \033[32m{status['status']}\033[0m")
    print(f"  • Database Backend:   \033[36m{status['backend'].upper()}\033[0m")
    print(f"  • Current Node ID:    {status['current_node_id']}")
    print(f"  • Is Elected Leader:  {'✔ Yes' if status['is_leader'] else 'Follower'}")
    assert status["status"] == "HEALTHY"

    # 2. Register a simulated secondary replica node
    replica_id = "cp-replica-us-west-2"
    print(f"\n📡 Registering secondary control plane replica: \033[33m{replica_id}\033[0m...")
    hb_res = api_call("/v1/cluster/ha/heartbeat", method="POST", data={
        "node_id": replica_id,
        "host": "10.0.2.15",
        "port": 8080,
        "role": "FOLLOWER"
    })
    print(f"✔ Replica Heartbeat Acknowledged at timestamp {hb_res['timestamp']:.2f}")

    # 3. Verify node registry
    updated_status = api_call("/v1/cluster/ha/status")
    print(f"✔ Active Nodes Count: {updated_status['active_nodes_count']}")
    node_ids = [n["node_id"] for n in updated_status["nodes"]]
    assert replica_id in node_ids, "Replica must be present in HA cluster registry"

    # 4. Simulate Leader Election
    print(f"\n🗳 Triggering Leader Election for: \033[32m{replica_id}\033[0m...")
    elect_res = api_call("/v1/cluster/ha/elect", method="POST", data={"node_id": replica_id})
    assert elect_res["status"] == "ELECTED"
    assert elect_res["new_leader"] == replica_id

    # Verify new leader in cluster
    status_post_election = api_call("/v1/cluster/ha/status")
    leader_node = status_post_election["leader"]
    print(f"✔ New Cluster Leader Confirmed: \033[32m{leader_node['node_id']}\033[0m (role={leader_node['role']})")
    assert leader_node["node_id"] == replica_id

    # Restore original leader
    orig_node = status["current_node_id"]
    api_call("/v1/cluster/ha/elect", method="POST", data={"node_id": orig_node})
    print(f"✔ Primary node {orig_node} re-elected cleanly.")

    print("=" * 70)
    print("🎉 Example 44 passed successfully!\n")

if __name__ == "__main__":
    main()
