import asyncio
import ipaddress
import socket
import unittest
from unittest.mock import MagicMock, patch

from agent import bridge_relay


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class BridgeRelayTests(unittest.IsolatedAsyncioTestCase):
    async def _ask(self, subnet):
        """Send one message through a relay on 127.0.0.1 to an upper-casing server on ::1."""
        async def upper(reader, writer):
            writer.write((await reader.read()).upper())
            await writer.drain()
            writer.close()

        port = free_port()
        target = await asyncio.start_server(upper, "::1", port)
        relay = await bridge_relay.start_relay("127.0.0.1", port, "::1", ipaddress.ip_network(subnet))
        async with target, relay:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                writer.write(b"hello")
                writer.write_eof()
                return await asyncio.wait_for(reader.read(), 5)
            except ConnectionError:
                return b""
            finally:
                writer.close()

    async def test_passes_both_directions_for_the_bridge_network(self):
        self.assertEqual(await self._ask("127.0.0.0/8"), b"HELLO")

    async def test_refuses_peers_outside_the_bridge_network(self):
        self.assertEqual(await self._ask("172.17.0.0/16"), b"")

    async def test_not_started_for_a_remote_server_or_on_a_mac(self):
        docker = MagicMock()
        with patch.object(bridge_relay.sys, "platform", "linux"):
            self.assertIsNone(await bridge_relay.relay_for_containers(docker, "https://fereld.example.com"))
        with patch.object(bridge_relay.sys, "platform", "darwin"):
            self.assertIsNone(await bridge_relay.relay_for_containers(docker, "http://127.0.0.1:8080"))
        docker.networks.get.assert_not_called()

    async def test_a_failure_does_not_stop_the_worker(self):
        docker = MagicMock()
        docker.networks.get.side_effect = RuntimeError("no bridge")
        with patch.object(bridge_relay.sys, "platform", "linux"):
            self.assertIsNone(await bridge_relay.relay_for_containers(docker, "http://127.0.0.1:8080"))

    def test_reads_the_ipv4_gateway(self):
        docker = MagicMock()
        docker.networks.get.return_value.attrs = {"IPAM": {"Config": [
            {"Subnet": "fd00::/64", "Gateway": "fd00::1"}, {"Subnet": "172.17.0.0/16", "Gateway": "172.17.0.1"}]}}
        self.assertEqual(bridge_relay.bridge_network(docker), ("172.17.0.1", ipaddress.ip_network("172.17.0.0/16")))


if __name__ == "__main__":
    unittest.main()
