import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import notification_design as nd


class NotificationDesignTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._patch = patch.object(nd.app_paths, "config_dir", return_value=self.root)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self._tmp.cleanup()

    def test_default_design_created_and_listed(self):
        designs = nd.list_designs()
        self.assertEqual([d["name"] for d in designs], ["default"])
        path = self.root / "ui" / "notification" / "notify-design-default.json"
        self.assertTrue(path.is_file())

    def test_save_read_delete_roundtrip(self):
        saved = nd.save_design("my", {
            "title": "{config} · {total}",
            "icon": "bolt",
            "show_pause": False,
            "stats": {"state": True, "speed": False, "volume": True},
        })
        self.assertEqual(saved["name"], "my")
        self.assertEqual(saved["icon"], "bolt")
        self.assertFalse(saved["show_pause"])
        self.assertFalse(saved["stats"]["speed"])

        path = self.root / "ui" / "notification" / "notify-design-my.json"
        self.assertTrue(path.is_file())
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(raw["icon"], "bolt")

        loaded = nd.read_design("my")
        self.assertEqual(loaded["title"], "{config} · {total}")

        self.assertTrue(nd.delete_design("my"))
        self.assertFalse(path.exists())
        with self.assertRaises(FileNotFoundError):
            nd.read_design("my")

    def test_default_cannot_be_deleted(self):
        nd.ensure_default()
        with self.assertRaises(ValueError):
            nd.delete_design("default")

    def test_normalize_rejects_bad_icon_and_name(self):
        d = nd.normalize_design({"icon": "nope", "name": "../evil"}, "x")
        self.assertEqual(d["icon"], "shield")
        self.assertEqual(d["name"], "x")
        self.assertNotIn("..", nd.design_path("../evil").name)

    def test_render_title_and_stats(self):
        design = {
            "title": "{config} · {total}",
            "body": "{state} · {speed}\n{volume}",
            "icon": "globe",
            "show_pause": True,
            "show_disconnect": False,
            "stats": {"state": True, "speed": True, "volume": True},
        }
        out = nd.render(
            design, "DE", "Подключено",
            speed_down=1024, speed_up=2048, down=1024 * 1024, up=1024 * 1024,
        )
        self.assertEqual(out["title"], "DE · 2.0 МБ")
        self.assertIn("Подключено", out["content"])
        self.assertIn("↓", out["content"])
        self.assertIn("Загружено", out["body"])
        self.assertIn("\n", out["body"])
        self.assertEqual(out["subtext"], "")
        self.assertEqual(out["icon"], "globe")
        self.assertFalse(out["show_disconnect"])
        self.assertEqual(out["stats"], ["state", "speed", "volume"])

    def test_body_template_and_disabled_stats(self):
        design = {
            "title": "{config}",
            "body": "{state}\n{volume}",
            "stats": {"state": True, "speed": False, "volume": False},
        }
        out = nd.render(
            design, "DE", "Подключено",
            speed_down=1024, speed_up=2048, down=1024 * 1024, up=1024 * 1024,
        )
        self.assertEqual(out["content"], "Подключено")
        self.assertEqual(out["subtext"], "")
        self.assertNotIn("Загружено", out["body"])

    def test_body_keeps_multiline(self):
        design = {
            "title": "{config}",
            "body": "Строка 1\nСтрока 2\n\nСтрока 3",
            "stats": {"state": True, "speed": True, "volume": True},
        }
        out = nd.render(
            design, "DE", "Подключено",
            speed_down=1024, speed_up=2048, down=1024, up=1024,
        )
        self.assertEqual(out["content"], "Строка 1")
        self.assertEqual(out["body"], "Строка 1\nСтрока 2\n\nСтрока 3")

    def test_stats_catalog_has_placeholders(self):
        import xray_stats

        ids = [item["id"] for item in xray_stats.STATS_CATALOG]
        self.assertIn("state", ids)
        self.assertIn("online_users", ids)
        self.assertIn("system", ids)
        self.assertEqual(
            xray_stats.enabled_ids({"state": True, "speed": False, "volume": False}),
            ["state"],
        )

    def test_active_name_falls_back_to_default(self):
        class Cfg:
            def __init__(self, value):
                self.value = value

            def get(self, key, default=None):
                return self.value if key == "notification_design" else default

        nd.ensure_default()
        self.assertEqual(nd.active_name(Cfg("missing")), "default")
        nd.save_design("custom", {"title": "{config}"})
        self.assertEqual(nd.active_name(Cfg("custom")), "custom")


if __name__ == "__main__":
    unittest.main()
