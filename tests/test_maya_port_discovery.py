import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cgi_pipeline.server import ports


class MayaPortDiscoveryTests(unittest.TestCase):
    def test_discovery_probes_in_parallel_and_keeps_port_order(self):
        active = 0
        max_active = 0
        lock = threading.Lock()

        def fake_probe(port, timeout):
            nonlocal active, max_active
            self.assertEqual(timeout, 0.05)
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.02 if port % 2 else 0.01)
            with lock:
                active -= 1
            return port in {7001, 7003}

        with (
            patch.object(ports, "maya_scan_ports", return_value=list(range(7001, 7005))),
            patch.object(ports, "_maya_listening_ports", return_value={7001, 7002, 7003}),
            patch.object(ports, "_probe_maya_port", side_effect=fake_probe) as probe,
        ):
            result = ports.discover_maya_ports(timeout=0.05, max_workers=4)

        self.assertGreater(max_active, 1)
        self.assertEqual(result, [7001, 7003])
        self.assertEqual({call.args[0] for call in probe.call_args_list}, {7001, 7002, 7003})

    def test_empty_scan_range_returns_immediately(self):
        with patch.object(ports, "maya_scan_ports", return_value=[]):
            self.assertEqual(ports.discover_maya_ports(), [])

    def test_default_range_includes_boundaries_and_existing_custom_sessions(self):
        with patch.dict('os.environ', {}, clear=True):
            scan = ports.maya_scan_ports()
        self.assertEqual((scan[0], scan[-1], len(scan)), (7000, 8000, 1001))
        self.assertIn(7666, scan)
        self.assertIn(7667, scan)

    def test_only_local_listeners_owned_by_maya_are_probed(self):
        def conn(ip, port, pid=1, status=ports.psutil.CONN_LISTEN):
            return SimpleNamespace(laddr=SimpleNamespace(ip=ip, port=port), status=status, pid=pid)

        connections = [
            conn('127.0.0.1', 7000),
            conn('0.0.0.0', 7667),
            conn('127.0.0.1', 8000),
            conn('127.0.0.1', 8100),
            conn('192.0.2.10', 7668, pid=3),
            conn('127.0.0.1', 7669, pid=3, status=ports.psutil.CONN_ESTABLISHED),
            conn('127.0.0.1', 7666, pid=2),
        ]

        def process(pid):
            return SimpleNamespace(name=lambda: {1: 'Maya.EXE', 2: 'python.exe'}[pid])

        with (
            patch.dict('os.environ', {'MAYA_FOREGROUND_PORTS': '8100'}, clear=True),
            patch.object(ports.psutil, 'net_connections', return_value=connections) as snapshot,
            patch.object(ports.psutil, 'Process', side_effect=process) as lookup,
            patch.object(ports, '_probe_maya_port', return_value=True),
        ):
            self.assertEqual(ports.discover_maya_ports(), [7000, 7667, 8000, 8100])
        snapshot.assert_called_once_with(kind='tcp4')
        self.assertEqual([call.args[0] for call in lookup.call_args_list], [1, 2])

    def test_explicit_ports_extend_range_without_widening_every_probe(self):
        with patch.dict('os.environ', {
            'MAYA_FOREGROUND_PORT_START': '7001',
            'MAYA_FOREGROUND_PORT_END': '7002',
            'MAYA_FOREGROUND_PORTS': '7123, 7002;7200',
        }, clear=False):
            self.assertEqual(ports.maya_scan_ports(), [7001, 7002, 7123, 7200])

    def test_invalid_explicit_port_fails_loudly(self):
        with patch.dict('os.environ', {'MAYA_FOREGROUND_PORTS': 'not-a-port'}, clear=False):
            with self.assertRaisesRegex(ValueError, 'invalid MAYA_FOREGROUND_PORTS'):
                ports.maya_scan_ports()


if __name__ == "__main__":
    unittest.main()
