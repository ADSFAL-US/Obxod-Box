import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from installer.core import (
    CoreVersionDecision,
    InstallConfig,
    InstallMode,
    ObxodBoxInstaller,
)

PAYLOAD_NET_UTILS = '''
RECOMMENDED_XRAY_VERSION = "26.9.9"
SUPPORTED_XRAY_VERSIONS = ("26.10.31", "26.10.21", "26.9.9", "26.3.27", "26.2.6")
XRAY_RELEASES = (("26.10.31", False), ("26.9.9", False), ("26.2.6", False))
'''


class ResolveCoreVersionTests(unittest.TestCase):
    def _setup(self, tmp: Path, config: dict | None, silent: bool = False):
        install_path = tmp / "app"
        install_path.mkdir()
        (install_path / "main.py").write_text("", encoding="utf-8")
        if config is not None:
            cfg_dir = install_path / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "app-config.json").write_text(
                json.dumps(config), encoding="utf-8"
            )

        payload = tmp / "payload"
        payload.mkdir()
        (payload / "net_utils.py").write_text(PAYLOAD_NET_UTILS, encoding="utf-8")

        installer = ObxodBoxInstaller(
            InstallConfig(
                install_path=install_path,
                mode=InstallMode.CLI,
                silent=silent,
            )
        )
        installer.temp_dir = payload
        return installer, install_path

    def _read(self, install_path: Path) -> dict:
        return json.loads(
            (install_path / "cfg" / "app-config.json").read_text(encoding="utf-8")
        )

    def test_fresh_install_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            installer, install_path = self._setup(Path(tmp), None)
            self.assertIs(
                installer.resolve_core_version(), CoreVersionDecision.UNCHANGED
            )
            self.assertFalse((install_path / "cfg" / "app-config.json").exists())

    def test_missing_version_set_to_recommended(self):
        with tempfile.TemporaryDirectory() as tmp:
            installer, install_path = self._setup(Path(tmp), {"mode": "tun"})
            self.assertIs(
                installer.resolve_core_version(), CoreVersionDecision.UPDATED
            )
            data = self._read(install_path)
            self.assertEqual(data["xray_version"], "26.9.9")
            self.assertFalse(data["xray_version_explicit"])

    def test_same_version_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            installer, install_path = self._setup(
                Path(tmp), {"xray_version": "26.9.9", "xray_version_explicit": True}
            )
            self.assertIs(
                installer.resolve_core_version(), CoreVersionDecision.UNCHANGED
            )
            self.assertTrue(self._read(install_path)["xray_version_explicit"])

    def test_version_in_old_range_silently_updated(self):
        with tempfile.TemporaryDirectory() as tmp:
            installer, install_path = self._setup(
                Path(tmp),
                {
                    "xray_version": "26.2.6",
                    "xray_version_explicit": True,
                    "xray_snapshot": {"supported": ["26.2.6", "26.3.27"]},
                },
            )
            self.assertIs(
                installer.resolve_core_version(), CoreVersionDecision.UPDATED
            )
            data = self._read(install_path)
            self.assertEqual(data["xray_version"], "26.9.9")
            self.assertFalse(data["xray_version_explicit"])

    def test_version_outside_range_needs_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            installer, install_path = self._setup(
                Path(tmp),
                {
                    "xray_version": "25.6.8",
                    "xray_version_explicit": True,
                    "xray_snapshot": {"supported": ["26.2.6", "26.3.27"]},
                },
            )
            self.assertIs(
                installer.resolve_core_version(), CoreVersionDecision.NEEDS_PROMPT
            )
            self.assertEqual(
                installer.core_prompt,
                {"current": "25.6.8", "recommended": "26.9.9"},
            )
            self.assertEqual(self._read(install_path)["xray_version"], "25.6.8")

    def test_silent_defers_choice_to_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            installer, install_path = self._setup(
                Path(tmp),
                {
                    "xray_version": "25.6.8",
                    "xray_snapshot": {"supported": ["26.2.6", "26.3.27"]},
                },
                silent=True,
            )
            self.assertIs(
                installer.resolve_core_version(), CoreVersionDecision.PENDING
            )
            data = self._read(install_path)
            self.assertEqual(data["xray_version"], "25.6.8")
            self.assertEqual(
                data["xray_version_pending_choice"],
                {"current": "25.6.8", "recommended": "26.9.9"},
            )

    def test_user_choice_keep(self):
        with tempfile.TemporaryDirectory() as tmp:
            installer, install_path = self._setup(
                Path(tmp),
                {
                    "xray_version": "25.6.8",
                    "xray_snapshot": {"supported": ["26.2.6", "26.3.27"]},
                },
            )
            installer.config.core_choice = "keep"
            self.assertIs(
                installer.resolve_core_version(), CoreVersionDecision.UPDATED
            )
            data = self._read(install_path)
            self.assertEqual(data["xray_version"], "25.6.8")
            self.assertTrue(data["xray_version_explicit"])

    def test_user_choice_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            installer, install_path = self._setup(
                Path(tmp),
                {
                    "xray_version": "25.6.8",
                    "xray_snapshot": {"supported": ["26.2.6", "26.3.27"]},
                },
            )
            installer.config.core_choice = "update"
            self.assertIs(
                installer.resolve_core_version(), CoreVersionDecision.UPDATED
            )
            data = self._read(install_path)
            self.assertEqual(data["xray_version"], "26.9.9")
            self.assertFalse(data["xray_version_explicit"])


class CoreCacheTests(unittest.TestCase):
    def _manager(self, tmp: Path, config: dict):
        from xray_manager import XrayManager

        class _App:
            def __init__(self, cfg):
                self.config = cfg

        class _Cfg:
            def __init__(self, data):
                self.data = data

            def get(self, key, default=None):
                return self.data.get(key, default)

        manager = XrayManager.__new__(XrayManager)
        manager.app = _App(_Cfg(config))
        manager.bin_dir = tmp / "bin"
        manager.cores_dir = manager.bin_dir / "cores"
        manager.cores_dir.mkdir(parents=True)
        manager.xray_exe = manager.bin_dir / "xray.exe"
        manager._core_version = None
        return manager

    def test_prune_keeps_selected_and_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = self._manager(
                Path(tmp),
                {
                    "xray_version": "25.6.8",
                    "xray_version_pending_choice": {"current": "25.7.26"},
                },
            )
            for version in ("26.9.9", "26.2.6", "25.6.8", "25.7.26", "24.1.1"):
                (manager.cores_dir / f"xray-{version}.exe").write_bytes(b"x")
            (manager.cores_dir / "notes.txt").write_text("x", encoding="utf-8")

            manager.prune_core_cache()

            remaining = sorted(p.name for p in manager.cores_dir.iterdir())
            self.assertIn("xray-26.9.9.exe", remaining)
            self.assertIn("xray-26.2.6.exe", remaining)
            self.assertIn("xray-25.6.8.exe", remaining)
            self.assertIn("xray-25.7.26.exe", remaining)
            self.assertIn("notes.txt", remaining)
            self.assertNotIn("xray-24.1.1.exe", remaining)

    def test_install_core_uses_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = self._manager(Path(tmp), {})
            cached = manager.cores_dir / "xray-26.9.9.exe"
            cached.write_bytes(b"binary")

            with patch("xray_manager.probe_core_version", return_value="26.9.9"):
                with patch("xray_manager.download_xray_version") as download:
                    manager.install_core("26.9.9")

            download.assert_not_called()
            self.assertTrue(manager.xray_exe.exists())
            self.assertTrue(cached.exists())
            self.assertEqual(manager._core_version, "26.9.9")

    def test_install_core_downloads_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = self._manager(Path(tmp), {})

            def fake_download(version, dest_dir, force=False, progress_cb=None):
                path = Path(dest_dir) / f"xray-{version}.exe"
                path.write_bytes(b"binary")
                return path

            with patch("xray_manager.probe_core_version", return_value="26.9.9"):
                with patch(
                    "xray_manager.download_xray_version", side_effect=fake_download
                ) as download:
                    manager.install_core("26.9.9")

            download.assert_called_once()
            self.assertTrue(manager.xray_exe.exists())

    def test_install_core_retries_broken_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = self._manager(Path(tmp), {})
            (manager.cores_dir / "xray-26.9.9.exe").write_bytes(b"broken")

            def fake_download(version, dest_dir, force=False, progress_cb=None):
                path = Path(dest_dir) / f"xray-{version}.exe"
                path.write_bytes(b"good")
                return path

            versions = iter(["26.9.8", "26.9.9"])
            with patch(
                "xray_manager.probe_core_version",
                side_effect=lambda *a, **k: next(versions),
            ):
                with patch(
                    "xray_manager.download_xray_version", side_effect=fake_download
                ) as download:
                    manager.install_core("26.9.9")

            download.assert_called_once()
            self.assertEqual(manager._core_version, "26.9.9")


class InstallerLaunchTests(unittest.TestCase):
    def test_launch_app_uses_cmd_without_duplicate_quotes(self):
        with tempfile.TemporaryDirectory() as tmp:
            install_path = Path(tmp)
            start_bat = install_path / "start.bat"
            start_bat.write_text("@echo off\n", encoding="utf-8")
            installer = ObxodBoxInstaller(
                InstallConfig(install_path=install_path)
            )

            with patch.dict("os.environ", {"COMSPEC": r"C:\Windows\System32\cmd.exe"}):
                with patch("installer.core.subprocess.Popen") as popen:
                    installer._launch_app()

            popen.assert_called_once_with(
                [
                    r"C:\Windows\System32\cmd.exe",
                    "/d",
                    "/c",
                    str(start_bat),
                ],
                cwd=str(install_path),
            )


if __name__ == "__main__":
    unittest.main()
