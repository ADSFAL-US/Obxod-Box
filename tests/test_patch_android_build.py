import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "patch_android_build.py"
_SPEC = importlib.util.spec_from_file_location("patch_android_build", _SCRIPT)
patch_android_build = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(patch_android_build)


class PatchAndroidBuildTests(unittest.TestCase):
    def test_release_signing_is_added_idempotently(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            gradle_file = app_dir / "build.gradle"
            gradle_file.write_text("android { buildTypes { release {} } }\n", encoding="utf-8")
            env = {
                "ANDROID_KEYSTORE_PATH": str(app_dir / "release.jks"),
                "ANDROID_KEYSTORE_PASSWORD": "not-written-to-gradle",
                "ANDROID_KEY_ALIAS": "release",
                "ANDROID_KEY_PASSWORD": "not-written-to-gradle",
            }
            with patch.dict(os.environ, env, clear=False):
                patch_android_build.patch_release_signing(app_dir)
                patched = gradle_file.read_text(encoding="utf-8")
                patch_android_build.patch_release_signing(app_dir)

            self.assertEqual(gradle_file.read_text(encoding="utf-8"), patched)
            self.assertIn("signingConfig signingConfigs.release", patched)
            self.assertIn('System.getenv("ANDROID_KEYSTORE_PASSWORD")', patched)
            self.assertNotIn("not-written-to-gradle", patched)


if __name__ == "__main__":
    unittest.main()
