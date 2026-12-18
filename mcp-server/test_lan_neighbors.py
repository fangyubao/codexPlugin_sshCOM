from unittest.mock import patch
from lan_neighbors import discover
import unittest
from lan_neighbors import parse


class NeighborTests(unittest.TestCase):
    def test_discovery(self):
        interface = dict(ip="10.0.0.1", network="10.0.0.0/24", name="test")
        replies = {ip:dict(ip=ip, sources=["mDNS"]) for ip in ("10.0.0.1","10.0.0.3","10.0.0.4","10.1.0.3")}
        cache = {"neighbors":[dict(ip="10.0.0.2",mac="a"),dict(ip="10.0.0.3",mac="b")]}
        with patch("lan_services.interfaces", return_value=[interface]), patch("lan_services.browse", return_value=(replies, [])), patch("lan_neighbors.read_neighbors",return_value=cache):
            rows = discover()["neighbors"]
            self.assertEqual([r["ip"] for r in rows],["10.0.0.3","10.0.0.4","10.0.0.2"])
            self.assertEqual(rows[0]["mac"],"b")
            with self.assertRaises(ValueError):
                discover("10.1.0.1")

    def test_platforms_and_filters(self):
        rows = parse("""  192.168.1.10  02-11-22-33-44-55  dynamic
192.168.1.2 0x1 0x2 02:11:22:33:44:51 * eth0
? (192.168.1.10) at 2:11:22:33:44:55 on en0
10.0.0.1 00:00:00:00:00:00
10.0.0.255 ff:ff:ff:ff:ff:ff
8.8.8.8 02:11:22:33:44:55""")
        self.assertEqual([r["ip"] for r in rows], ["192.168.1.2", "192.168.1.10"])
        self.assertEqual(len(parse("? (10.1.2.3) at 2:11:22:33:44:55 on en0")), 1)
