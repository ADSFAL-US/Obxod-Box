import importlib.util
import tempfile
import unittest
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "set_version.py"
_spec = importlib.util.spec_from_file_location("set_version", _SCRIPT)
set_version = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(set_version)

SAMPLE = """[tool.briefcase]
project_name = "Obxod-BOX"
version = "0.0.0"

[tool.briefcase.app.obxod-box]
version = "9.9.9"

[tool.ruff]
line-length = 100
"""


class SetVersionTests(unittest.TestCase):
    def test_updates_only_briefcase_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "pyproject.toml"
            path.write_text(SAMPLE, encoding="utf-8")
            version_path = root / "version.py"
            version_path.write_text(
                '"""App version."""\n\n__version__ = "0.0.0"\n',
                encoding="utf-8",
            )
            set_version.set_version("1.2.3", path)
            text = path.read_text(encoding="utf-8")
            self.assertIn('version = "1.2.3"', text)
            self.assertIn('version = "9.9.9"', text)
            self.assertIn("[tool.ruff]", text)
            self.assertIn('__version__ = "1.2.3"', version_path.read_text(encoding="utf-8"))

    def test_missing_section_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pyproject.toml"
            path.write_text("[tool.ruff]\nline-length = 100\n", encoding="utf-8")
            with self.assertRaises(SystemExit):
                set_version.set_version("1.0.0", path)


if __name__ == "__main__":
    unittest.main()
