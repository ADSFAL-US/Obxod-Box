import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import net_utils
import runtime_utils


class XrayVersionInvariantTests(unittest.TestCase):
    def test_recommended_matches_download_version(self):
        self.assertEqual(net_utils.RECOMMENDED_XRAY_VERSION, net_utils.XRAY_VERSION)

    def test_supported_range_is_stable_and_known(self):
        releases = dict(net_utils.XRAY_RELEASES)
        self.assertIn(net_utils.RECOMMENDED_XRAY_VERSION, net_utils.SUPPORTED_XRAY_VERSIONS)
        for version in net_utils.SUPPORTED_XRAY_VERSIONS:
            self.assertIn(version, releases)
            self.assertFalse(releases[version], f"{version} не стабильный релиз")

    def test_zip_url_uses_requested_version(self):
        url = net_utils.xray_zip_url("26.10.31")
        self.assertIn("/v26.10.31/", url)


class LogReaderTests(unittest.TestCase):
    def _write(self, path: Path, lines: list[str]) -> None:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_chunk_reads_from_end_and_reports_more(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "x-ray.log"
            self._write(log, [f"line {i}" for i in range(5000)])

            result = runtime_utils.read_log_chunk(log, 0, 10, chunk_bytes=4096)
            self.assertEqual(result["lines"][-1], "line 4999")
            self.assertEqual(len(result["lines"]), 10)
            self.assertTrue(result["has_more"])
            self.assertGreater(result["start_offset"], 0)

            first = runtime_utils.read_log_chunk(log, 0, 500, chunk_bytes=4096)
            second = runtime_utils.read_log_chunk(
                log, first["start_offset"], 500, chunk_bytes=4096
            )
            self.assertNotEqual(first["lines"], second["lines"])
            self.assertLess(second["start_offset"], first["start_offset"])

    def test_chunk_of_small_file_has_no_more(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "x-ray.log"
            self._write(log, ["a", "b", "c"])
            result = runtime_utils.read_log_chunk(log, 0, 200)
            self.assertEqual(result["lines"], ["a", "b", "c"])
            self.assertFalse(result["has_more"])

    def test_tail_returns_new_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "x-ray.log"
            self._write(log, ["a", "b"])
            size = log.stat().st_size
            with open(log, "a", encoding="utf-8") as f:
                f.write("c\n")
            result = runtime_utils.read_log_tail(log, size)
            self.assertFalse(result["reset"])
            self.assertEqual(result["lines"], ["c"])

    def test_tail_detects_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "x-ray.log"
            self._write(log, ["a", "b", "c"])
            result = runtime_utils.read_log_tail(log, 10_000)
            self.assertTrue(result["reset"])
            self.assertEqual(result["lines"], [])


class AutostartCommandTests(unittest.TestCase):
    def test_command_line_matches_shortcut(self):
        import autostart

        base = autostart.command_line(False)
        self.assertTrue(base.startswith("cmd.exe /c "))
        self.assertIn("start.bat", base)
        self.assertNotIn("--tray", base)
        self.assertTrue(autostart.command_line(True).endswith(" --tray"))


class GeofilesForceTests(unittest.TestCase):
    def test_force_reports_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(
                net_utils, "_urlretrieve_with_progress", side_effect=OSError("boom")
            ):
                with self.assertRaises(RuntimeError):
                    net_utils.download_geofiles(Path(tmp), force=True)
            self.assertFalse((Path(tmp) / "geoip.dat").exists())


class ActiveConfigSelectionTests(unittest.TestCase):
    def test_keeps_previous_id(self):
        records = [{"id": "a"}, {"id": "b"}]
        self.assertEqual(runtime_utils.select_active_index(records, "b"), 1)

    def test_falls_back_to_first(self):
        records = [{"id": "a"}, {"id": "b"}]
        self.assertEqual(runtime_utils.select_active_index(records, "gone"), 0)

    def test_empty_records(self):
        self.assertEqual(runtime_utils.select_active_index([], "a"), -1)


if __name__ == "__main__":
    unittest.main()
