import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import app_paths


class AppPathsWindowsTests(unittest.TestCase):
    def test_windows_paths_match_legacy_layout(self):
        with patch.object(app_paths, "_platform", return_value="windows"):
            self.assertEqual(app_paths.config_dir(), app_paths.APP_DIR / "cfg")
            self.assertEqual(app_paths.data_dir(), app_paths.APP_DIR)
            self.assertEqual(app_paths.logs_dir(), app_paths.APP_DIR / "logs")
            self.assertEqual(app_paths.bin_dir(), app_paths.APP_DIR / "bin")
            self.assertEqual(app_paths.geo_dir(), app_paths.APP_DIR / "geo")
            self.assertEqual(
                app_paths.routing_dir(), app_paths.APP_DIR / "cfg" / "routing"
            )
            self.assertEqual(
                app_paths.providers_dir(), app_paths.APP_DIR / "cfg" / "providers"
            )

    def test_assets_dir_is_app_dir_assets(self):
        self.assertEqual(app_paths.assets_dir(), app_paths.APP_DIR / "assets")


class AppPathsLinuxTests(unittest.TestCase):
    def test_xdg_paths(self):
        env = {
            "XDG_CONFIG_HOME": "/tmp/cfg",
            "XDG_DATA_HOME": "/tmp/data",
            "XDG_STATE_HOME": "/tmp/state",
        }
        with patch.object(app_paths, "_platform", return_value="linux"), \
                patch.dict(os.environ, env, clear=False):
            self.assertEqual(app_paths.config_dir(), Path("/tmp/cfg/obxod-box"))
            self.assertEqual(app_paths.data_dir(), Path("/tmp/data/obxod-box"))
            self.assertEqual(
                app_paths.logs_dir(), Path("/tmp/state/obxod-box/logs")
            )
            self.assertEqual(app_paths.bin_dir(), Path("/tmp/data/obxod-box/bin"))
            self.assertEqual(app_paths.geo_dir(), Path("/tmp/data/obxod-box/geo"))

    def test_xdg_fallbacks(self):
        with patch.object(app_paths, "_platform", return_value="linux"), \
                patch.dict(os.environ, {}, clear=True), \
                patch.object(app_paths, "_real_home", return_value=Path("/home/u")):
            self.assertEqual(
                app_paths.config_dir(), Path("/home/u/.config/obxod-box")
            )
            self.assertEqual(
                app_paths.data_dir(), Path("/home/u/.local/share/obxod-box")
            )
            self.assertEqual(
                app_paths.logs_dir(), Path("/home/u/.local/state/obxod-box/logs")
            )


class AppPathsAndroidTests(unittest.TestCase):
    def test_uses_app_paths_when_bound(self):
        class _Paths:
            config = "/data/cfg"
            data = "/data/data"
            logs = "/data/logs"

        class _App:
            paths = _Paths()

        with patch.object(app_paths, "_platform", return_value="android"), \
                patch.object(app_paths, "_app", _App()):
            self.assertEqual(app_paths.config_dir(), Path("/data/cfg"))
            self.assertEqual(app_paths.data_dir(), Path("/data/data"))
            self.assertEqual(app_paths.logs_dir(), Path("/data/logs"))
            self.assertEqual(app_paths.bin_dir(), Path("/data/data/bin"))


class RealHomeTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform != "win32", "pwd недоступен на Windows")
    def test_pkexec_uid_uses_passwd_home(self):
        with patch.dict(os.environ, {"PKEXEC_UID": str(os.getuid())}, clear=False):
            self.assertEqual(app_paths._real_home(), Path.home())

    def test_without_uid_uses_home(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("PKEXEC_UID", "SUDO_UID")}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(app_paths._real_home(), Path.home())


if __name__ == "__main__":
    unittest.main()
