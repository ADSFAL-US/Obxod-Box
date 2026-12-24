import subprocess
import unittest
from unittest.mock import patch

from xray_manager import XrayManager


class PhysicalInterfaceTests(unittest.TestCase):
    def setUp(self):
        self.manager = XrayManager.__new__(XrayManager)

    @patch("xray_manager.subprocess.run")
    @patch("xray_manager.sys.platform", "win32")
    def test_windows_selects_physical_adapter_from_default_route(self, run):
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="Wi-Fi\n", stderr=""
        )
        with patch.object(subprocess, "CREATE_NO_WINDOW", 0, create=True):
            name = self.manager._get_physical_interface()

        self.assertEqual(name, "Wi-Fi")
        command = run.call_args.args[0][3]
        self.assertIn("$family = 'IPv4'", command)
        self.assertIn("$family = 'IPv6'", command)
        self.assertIn("Get-NetAdapter -Physical", command)
        self.assertIn("$_.RouteMetric + (Get-NetIPInterface", command)
        self.assertIn("$route.InterfaceIndex", command)
        self.assertIn("$_.ifIndex -eq $route.InterfaceIndex", command)
        self.assertIn("if ($route -and $physical)", command)
        self.assertLess(
            command.index("Get-NetAdapter -Physical"), command.index("Get-NetRoute")
        )

    @patch("xray_manager.subprocess.run")
    @patch("xray_manager.sys.platform", "win32")
    def test_windows_shows_error_when_route_is_not_physical(self, run):
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        with patch.object(subprocess, "CREATE_NO_WINDOW", 0, create=True):
            with self.assertRaisesRegex(RuntimeError, "Отключите другие VPN"):
                self.manager._get_physical_interface()

    @patch("xray_manager.subprocess.run")
    @patch("xray_manager.sys.platform", "win32")
    def test_windows_shows_error_when_route_probe_fails(self, run):
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="Ethernet", stderr="probe failed"
        )
        with patch.object(subprocess, "CREATE_NO_WINDOW", 0, create=True):
            with self.assertRaisesRegex(RuntimeError, "Отключите другие VPN"):
                self.manager._get_physical_interface()


if __name__ == "__main__":
    unittest.main()
