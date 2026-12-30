"""Let containers reach a control plane that listens only on 127.0.0.1.

Docker Desktop forwards host.docker.internal to the host's loopback. Docker on Linux does not, so
Queue, Dict and nested calls in a task could not reach a local server. The worker listens on the
bridge gateway address and passes connections on. Only peers inside the bridge network are accepted,
and the control plane still checks their key.
"""
import asyncio
import ipaddress
import sys
from urllib.parse import urlparse

LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def bridge_network(docker_client):
    """Return (gateway, subnet) of Docker's default bridge, or None when there is no IPv4 gateway."""
    for entry in (docker_client.networks.get("bridge").attrs.get("IPAM") or {}).get("Config") or []:
        gateway, subnet = entry.get("Gateway"), entry.get("Subnet")
        if gateway and subnet and ":" not in gateway:
            return gateway, ipaddress.ip_network(subnet, strict=False)
    return None


async def _copy(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except OSError:
        writer.close()


async def start_relay(listen_host, port, target_host, subnet):
    """Listen on listen_host:port and pass connections from subnet to target_host:port."""
    async def handle(reader, writer):
        upstream = None
        try:
            if ipaddress.ip_address(writer.get_extra_info("peername")[0]) not in subnet:
                return
            up_reader, upstream = await asyncio.open_connection(target_host, port)
            await asyncio.gather(_copy(reader, upstream), _copy(up_reader, writer))
        except OSError:
            pass
        finally:
            writer.close()
            if upstream is not None:
                upstream.close()

    return await asyncio.start_server(handle, listen_host, port)


async def relay_for_containers(docker_client, server_url):
    """Start the relay when this worker needs one. Return the server, or None."""
    url = urlparse(server_url)
    if not sys.platform.startswith("linux") or url.hostname not in LOOPBACK:
        return None
    try:
        network = await asyncio.get_running_loop().run_in_executor(None, bridge_network, docker_client)
        if network is None:
            return None
        gateway, subnet = network
        port = url.port or (443 if url.scheme == "https" else 80)
        return await start_relay(gateway, port, url.hostname, subnet)
    except Exception as exc:
        # Expected when the control plane already listens on every address, or with rootless Docker.
        print(f"[Worker] Containers may not reach {server_url}: {exc}")
        return None
