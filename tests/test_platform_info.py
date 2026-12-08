import sys
import unittest
from unittest.mock import patch

import platform_info
from platform_info import Platform


class PlatformDetectionTests(unittest.TestCase):
    def setUp(self):
        platform_info.get_platform.cache_clear()

    def tearDown(self):
        platform_info.get_platform.cache_clear()

    def test_android_by_sys_platform(self):
        with patch.object(sys, "platform", "android"):
            self.assertEqual(platform_info.get_platform(), Platform.ANDROID)

    def test_android_by_api_level(self):
        with patch.object(sys, "platform", "linux"), \
                patch.object(sys, "getandroidapilevel", 34, create=True):
            self.assertEqual(platform_info.get_platform(), Platform.ANDROID)

    def test_linux(self):
        with patch.object(sys, "platform", "linux"):
            self.assertEqual(platform_info.get_platform(), Platform.LINUX)

    def test_capabilities(self):
        with patch.object(platform_info, "get_platform", return_value=Platform.ANDROID):
            self.assertFalse(platform_info.supports_core_switch())
            self.assertFalse(platform_info.supports_autostart())
            self.assertEqual(platform_info.tun_backend(), "vpnservice")
        with patch.object(platform_info, "get_platform", return_value=Platform.LINUX):
            self.assertTrue(platform_info.supports_core_switch())
            self.assertTrue(platform_info.supports_autostart())
            self.assertEqual(platform_info.tun_backend(), "native")
        with patch.object(platform_info, "get_platform", return_value=Platform.WINDOWS):
            self.assertEqual(platform_info.tun_backend(), "wintun")


if __name__ == "__main__":
    unittest.main()
